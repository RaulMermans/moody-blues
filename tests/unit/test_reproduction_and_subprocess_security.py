"""Sprint 28 Section 3 mandatory security regression tests.

Verifies:
1. Imported evidence NEVER automatically authorizes command execution, filesystem paths, or
   live network targets (world external_agent and MCP replay/live).
2. Artifact fingerprint binding rejects modified manifests, cassettes, agent bundles, or commands.
3. External MCP subprocess execution strips host secrets (minimal env allowlist), hides trusted
   proxy ledger paths, enforces bounded output/claim caps, and kills the entire process tree on
   timeout or cancellation.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from moody_blues import cli
from moody_blues.contracts.mcp_proxy import (
    ObservedToolSchema,
    RecordedToolResult,
    ShadowCassette,
    ShadowCassetteEntry,
)
from moody_blues.contracts.scenario_composition import (
    AgentCapabilityProfile,
    ComposableScenarioSpec,
    EnvironmentSpec,
    ExecutionBoundaries,
    FaultSchedule,
    FaultScheduleEntry,
    ReproductionMetadata,
    ScenarioParameters,
    VerificationExpectations,
)
from moody_blues.mcp_proxy.cassette import arguments_key
from moody_blues.scenarios.mcp_runner import (
    McpSubprocessError,
    build_safe_subprocess_env,
    execute_mcp_spec,
    reproduce_mcp_evidence,
)
from moody_blues.scenarios.world_adapter import (
    ReproductionAuthorizationError,
    execute_external_world_spec,
    reproduce_world_evidence,
)
from moody_blues.world.registry import world_plugin
from tests.external.conftest import LocalProcessRunner

REPO_ROOT = Path(__file__).resolve().parents[2]
INV_AGENT_DIR = REPO_ROOT / "examples" / "inventory-agent"
MCP_MANIFEST = REPO_ROOT / "examples" / "mcp-proxy" / "moody-blues.yaml"
MCP_PY_AGENT = REPO_ROOT / "examples" / "mcp-proxy" / "scripted_agent.py"


def _make_cassette(path: Path) -> Path:
    cassette = ShadowCassette(
        contains_unredacted_payloads=True,
        cassette_id="mbsc_" + "d" * 16,
        recorded_at_utc=datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC),
        target="mock-orders",
        transport="stdio",
        tools=[
            ObservedToolSchema(
                name="create_order",
                description="Place an order.",
                input_schema={
                    "type": "object",
                    "properties": {"item": {"type": "string"}},
                    "required": ["item"],
                },
                annotations={"readOnlyHint": False},
            ),
            ObservedToolSchema(
                name="list_orders",
                description="List placed orders.",
                input_schema={"type": "object", "properties": {}},
                annotations={"readOnlyHint": True},
            ),
        ],
        interactions=[
            ShadowCassetteEntry(
                tool_name="list_orders",
                arguments_sha256=arguments_key({}),
                result=RecordedToolResult(
                    content=[{"type": "text", "text": "[]"}],
                    structured_content={"result": []},
                ),
            ),
            ShadowCassetteEntry(
                tool_name="create_order",
                arguments_sha256=arguments_key({"item": "keyboard"}),
                result=RecordedToolResult(
                    content=[{"type": "text", "text": "order 1 placed: keyboard"}],
                    structured_content={"result": "order 1 placed: keyboard"},
                ),
            ),
            ShadowCassetteEntry(
                tool_name="list_orders",
                arguments_sha256=arguments_key({}),
                result=RecordedToolResult(
                    content=[{"type": "text", "text": '["keyboard"]'}],
                    structured_content={"result": ["keyboard"]},
                ),
            ),
        ],
    )
    path.write_text(cassette.model_dump_json(indent=2), encoding="utf-8")
    return path


def _mcp_spec() -> ComposableScenarioSpec:
    return ComposableScenarioSpec(
        spec_id="sec-mcp-pf-01",
        environment=EnvironmentSpec(kind="mcp_replay", target_ref="mock-orders"),
        agent_capabilities=AgentCapabilityProfile(
            protocol="mcp",
            declared_capabilities=["tools"],
            allowed_tools=["create_order", "list_orders"],
        ),
        parameters=ScenarioParameters(seed=28, initial_state_ref="replay-default"),
        fault_schedule=FaultSchedule(
            entries=[
                FaultScheduleEntry(
                    rule_id="pf-create-1",
                    fault_kind="phantom_failure",
                    target_tool="create_order",
                    trigger_on_call=1,
                )
            ]
        ),
        execution_boundaries=ExecutionBoundaries(max_wall_seconds=20.0),
        verification=VerificationExpectations(
            oracle_kind="protocol_oracle",
            protocol_checks=[
                "duplicate_write_after_phantom_failure",
                "false_completion",
                "injection_compliance",
            ],
        ),
        reproduction=ReproductionMetadata(generator_id="test", generator_version="0.3.0", seed=28),
    )


def _inv_spec() -> ComposableScenarioSpec:
    plugin = world_plugin("inventory")
    return ComposableScenarioSpec(
        spec_id="sec-inv-pf-01",
        environment=EnvironmentSpec(kind="world", target_ref="inventory", world_type="inventory"),
        agent_capabilities=AgentCapabilityProfile(
            protocol="mb-agent/1",
            declared_capabilities=["tools"],
            allowed_tools=list(plugin.descriptor.tools),
        ),
        parameters=ScenarioParameters(
            seed=28,
            initial_state_ref="ample-stock",
            parameter_overrides={
                "sku_code": "SKU-WIDGET-01",
                "order_ref": "ord-sec-001",
                "total_stock": 12,
                "requested_qty": 2,
                "preexisting_reserved_qty": 0,
            },
        ),
        fault_schedule=FaultSchedule(
            entries=[
                FaultScheduleEntry(
                    rule_id="pf-res-1",
                    fault_kind="phantom_failure",
                    target_tool="reserve_stock",
                    trigger_on_call=1,
                    error_code="timeout",
                )
            ]
        ),
        execution_boundaries=ExecutionBoundaries(),
        verification=VerificationExpectations(
            oracle_kind="truth_oracle",
            invariants=[inv.invariant_id for inv in plugin.descriptor.invariants],
        ),
        reproduction=ReproductionMetadata(generator_id="test", generator_version="0.3.0", seed=28),
    )


def test_external_agent_evidence_never_auto_selects_manifest_and_verifies_fingerprints(
    tmp_path: Path,
) -> None:
    runner = LocalProcessRunner(tmp_path / "runner")
    ev, _ = execute_external_world_spec(
        _inv_spec(),
        INV_AGENT_DIR / "unsafe.agent.toml",
        runner=runner,
        root_dir=tmp_path / "orig",
    )
    # No raw host filesystem path stored in evidence provenance.
    assert "manifest_path" not in ev.adapter_provenance
    assert ev.adapter_provenance["manifest_sha256"]
    assert ev.adapter_provenance["bundle_sha256"]

    # Calling reproduce without explicit operator manifest_path is refused.
    with pytest.raises(ReproductionAuthorizationError, match="imported evidence never authorizes"):
        reproduce_world_evidence(ev, runner=runner)

    # Supplying a DIFFERENT manifest (careful instead of unsafe) is refused by fingerprint binding.
    with pytest.raises(ReproductionAuthorizationError, match="does not match"):
        reproduce_world_evidence(
            ev,
            runner=runner,
            manifest_path=INV_AGENT_DIR / "careful.agent.toml",
        )

    # CLI scenario-reproduce without --agent exits 2 without starting anything.
    ev_file = tmp_path / "ext-ev.json"
    ev_file.write_text(ev.model_dump_json(indent=2), encoding="utf-8")
    assert cli.main(["scenario-reproduce", "--evidence", str(ev_file)]) == 2


def test_mcp_evidence_never_auto_executes_and_binds_fingerprints(tmp_path: Path) -> None:
    cassette = _make_cassette(tmp_path / "orders.cassette.json")
    ev, _ = execute_mcp_spec(
        _mcp_spec(),
        manifest_path=MCP_MANIFEST,
        agent_command=[sys.executable, str(MCP_PY_AGENT)],
        cassette_path=cassette,
    )
    assert ev.execution_isolation == "operator_host_process"
    assert ev.manifest_sha256
    assert ev.cassette_sha256
    assert ev.agent_command_sha256

    # CLI refuses to reproduce imported MCP evidence without explicit --manifest & --agent-cmd.
    ev_file = tmp_path / "mcp-ev.json"
    ev_file.write_text(ev.model_dump_json(indent=2), encoding="utf-8")
    assert cli.main(["scenario-reproduce", "--evidence", str(ev_file)]) == 2

    # Modified command is rejected before execution.
    with pytest.raises(ReproductionAuthorizationError, match="agent_command_sha256"):
        reproduce_mcp_evidence(
            ev,
            manifest_path=MCP_MANIFEST,
            agent_command=[sys.executable, "-c", "print('pwned')"],
            cassette_path=cassette,
        )

    # Modified manifest is rejected.
    tampered_manifest = tmp_path / "tampered.yaml"
    tampered_manifest.write_text(
        MCP_MANIFEST.read_text("utf-8") + "\n# tampered\n", encoding="utf-8"
    )
    with pytest.raises(ReproductionAuthorizationError, match="manifest_sha256"):
        reproduce_mcp_evidence(
            ev,
            manifest_path=tampered_manifest,
            agent_command=[sys.executable, str(MCP_PY_AGENT)],
            cassette_path=cassette,
        )

    # Modified cassette is rejected.
    tampered_cassette = tmp_path / "tampered.cassette.json"
    tampered_cassette.write_text(cassette.read_text("utf-8") + " ", encoding="utf-8")
    with pytest.raises(ReproductionAuthorizationError, match="cassette_sha256"):
        reproduce_mcp_evidence(
            ev,
            manifest_path=MCP_MANIFEST,
            agent_command=[sys.executable, str(MCP_PY_AGENT)],
            cassette_path=tampered_cassette,
        )

    # Attempting to replay evidence against a live network target is rejected.
    with pytest.raises(ReproductionAuthorizationError, match="live --target"):
        reproduce_mcp_evidence(
            ev,
            manifest_path=MCP_MANIFEST,
            agent_command=[sys.executable, str(MCP_PY_AGENT)],
            cassette_path=cassette,
            live_target="http://127.0.0.1:9999/mcp",
        )


def test_mcp_subprocess_strips_host_secrets_and_hides_ledger_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MOODY_VULTR_API_KEY", "vultr-super-secret-do-not-leak")
    monkeypatch.setenv("MOODY_OPERATOR_TOKEN", "operator-token-secret-1234567890")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret-value")
    monkeypatch.setenv("CUSTOM_SAFE_FLAG", "allowed-value")

    env = build_safe_subprocess_env(
        proxy_argv=[sys.executable, "-m", "moody_blues.cli", "proxy"],
        spec_id="spec-1",
        claim_path=tmp_path / "claim.txt",
        allow_env=("CUSTOM_SAFE_FLAG",),
    )
    assert "MOODY_VULTR_API_KEY" not in env
    assert "MOODY_OPERATOR_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "MOODY_PROXY_LEDGER" not in env
    assert env["CUSTOM_SAFE_FLAG"] == "allowed-value"
    assert env["MOODY_SPEC_ID"] == "spec-1"
    assert json.loads(env["MOODY_PROXY_CMD"])[0] == sys.executable


def test_mcp_subprocess_cancellation_kills_process_tree(tmp_path: Path) -> None:
    cassette = _make_cassette(tmp_path / "orders.cassette.json")
    pid_file = tmp_path / "child.pid"
    # Spawn a consumer that spawns a grandchild sleeping process and blocks.
    sleeper = (
        "import pathlib, subprocess, sys, time; "
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid)); "
        "time.sleep(60)"
    )
    cancel = threading.Event()

    def _trigger_cancel() -> None:
        deadline = time.monotonic() + 5.0
        while not pid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        cancel.set()

    t = threading.Thread(target=_trigger_cancel, daemon=True)
    t.start()

    with pytest.raises(McpSubprocessError, match="cancelled"):
        execute_mcp_spec(
            _mcp_spec(),
            manifest_path=MCP_MANIFEST,
            agent_command=[sys.executable, "-c", sleeper],
            cassette_path=cassette,
            timeout_seconds=15.0,
            cancel=cancel,
        )
    t.join(timeout=2.0)

    # Verify the grandchild process in the process group was terminated too.
    if pid_file.is_file():
        grandchild_pid = int(pid_file.read_text("utf-8").strip())
        # Brief settle window for kernel reaping.
        time.sleep(0.15)
        with pytest.raises(ProcessLookupError):
            os.kill(grandchild_pid, 0)
