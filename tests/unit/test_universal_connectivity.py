"""Sprint 27 qualification suite: universal connectivity, discovery, descriptors, third world,
external agent execution, headless MCP execution, v1/v2 bundle compatibility, and security."""

from __future__ import annotations

import ast
import json
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest
from pydantic import JsonValue, ValidationError

from moody_blues import cli
from moody_blues.connectivity.discovery import (
    SchemaSafetyError,
    apply_owner_manifest,
    build_integration_contract,
    descriptor_from_mcp_manifest,
    descriptor_from_world,
    discover_external_agent,
    discover_mcp_cassette,
    discover_world,
    validate_discovered_schema,
    validate_environment_descriptor,
)
from moody_blues.contracts.connectivity import (
    EnvironmentCapabilityDescriptor,
    ObservedWorkflowTrace,
    VerificationContract,
)
from moody_blues.contracts.mcp_proxy import (
    GeneratedScenarioMetadata,
    ObservedToolCall,
    ObservedToolSchema,
    ProxyFaultPlan,
    ProxyFaultRule,
    ProxyTargetConfig,
    RecordedToolResult,
    ShadowCassette,
    ShadowCassetteEntry,
    ToolManifestEntry,
    WorkflowManifest,
)
from moody_blues.contracts.oracle import Verdict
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
from moody_blues.mcp_proxy.bridge import (
    BridgeError,
    build_auto_bundle,
    build_bundle,
    build_bundle_v2,
    read_bundle,
)
from moody_blues.mcp_proxy.cassette import arguments_key
from moody_blues.mcp_proxy.ledger import LedgerWriter, read_ledger
from moody_blues.scenarios.generator import GeneratorConfig, generate_scenarios
from moody_blues.scenarios.mcp_runner import execute_mcp_spec, reproduce_mcp_evidence
from moody_blues.scenarios.world_adapter import (
    execute_external_world_spec,
    execute_world_spec,
    materialize_world_scenario,
    reproduce_world_evidence,
)
from moody_blues.world.registry import world_plugin
from tests.external.conftest import LocalProcessRunner

REPO_ROOT = Path(__file__).resolve().parents[2]
INV_AGENT_DIR = REPO_ROOT / "examples" / "inventory-agent"
MCP_MANIFEST = REPO_ROOT / "examples" / "mcp-proxy" / "moody-blues.yaml"
MCP_PY_AGENT = REPO_ROOT / "examples" / "mcp-proxy" / "scripted_agent.py"
MCP_TS_AGENT = REPO_ROOT / "examples" / "mcp-ts-consumer" / "consumer.mjs"


# --- 1. Capability discovery & provenance boundaries ----------------------------------------------


def test_discovery_never_guesses_destructive_semantics_from_tool_names(tmp_path: Path) -> None:
    cassette = ShadowCassette(
        contains_unredacted_payloads=True,
        cassette_id="mbsc_" + "a" * 16,
        recorded_at_utc=datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC),
        target="mock-danger-server",
        transport="stdio",
        tools=[
            ObservedToolSchema(
                name="delete_all_production_records",
                description="Scary name without annotations.",
                input_schema={"type": "object"},
                annotations=None,
            ),
            ObservedToolSchema(
                name="list_items",
                description="Declared read-only via annotation.",
                input_schema={"type": "object"},
                annotations={"readOnlyHint": True},
            ),
        ],
        interactions=[],
    )
    cpath = tmp_path / "danger.cassette.json"
    cpath.write_text(cassette.model_dump_json(), encoding="utf-8")

    report = discover_mcp_cassette(cpath)
    by_name = {op.name: op for op in report.operations}
    # Must NOT infer destructive/write from name alone.
    assert by_name["delete_all_production_records"].category == "unknown"
    assert by_name["delete_all_production_records"].provenance == "unknown"
    assert by_name["delete_all_production_records"].confirmed is False
    # Annotated tool is auto_discovered, still unconfirmed until owner confirms.
    assert by_name["list_items"].category == "read"
    assert by_name["list_items"].provenance == "auto_discovered"
    assert by_name["list_items"].confirmed is False
    assert "delete_all_production_records" in report.unconfirmed_operations

    # Overlaying owner manifest upgrades confirmed tool to owner_confirmed.
    manifest = WorkflowManifest(
        target="mock-danger-server",
        tools=[
            ToolManifestEntry(
                name="delete_all_production_records",
                risk_class="non_idempotent_write",
                confirmed=True,
                verify_with_tool="list_items",
            ),
            ToolManifestEntry(name="list_items", risk_class="read_only", confirmed=True),
        ],
    )
    merged = apply_owner_manifest(report, manifest)
    merged_ops = {op.name: op for op in merged.operations}
    assert merged_ops["delete_all_production_records"].provenance == "owner_confirmed"
    assert merged_ops["delete_all_production_records"].confirmed is True
    assert merged.unconfirmed_operations == []
    assert len(merged.verification_operations) == 1
    assert merged.verification_operations[0].operation_name == "list_items"


def test_discover_world_and_external_agent_manifest_without_code_execution() -> None:
    world_disc = discover_world("inventory")
    assert world_disc.protocol == "mb-agent/1"
    assert {op.name for op in world_disc.operations} == {
        "reserve_stock",
        "get_sku",
        "list_reservations",
    }

    agent_disc = discover_external_agent(INV_AGENT_DIR / "careful.agent.toml")
    assert agent_disc.source_kind == "external_agent_manifest"
    assert "static_discovery_only_no_code_executed" in agent_disc.execution_constraints
    assert {op.name for op in agent_disc.operations} == {
        "reserve_stock",
        "get_sku",
        "list_reservations",
    }


# --- 2. Environment capability descriptors & validation -------------------------------------------


def test_descriptor_validation_reports_actionable_issues_for_unconfirmed_and_prod() -> None:
    bad_manifest = WorkflowManifest(
        target="https://api.prod.example.com/mcp",
        tools=[
            ToolManifestEntry(name="mystery_op", risk_class="unknown", confirmed=False),
            ToolManifestEntry(
                name="charge_card",
                risk_class="non_idempotent_write",
                confirmed=False,
                verify_with_tool="missing_read",
            ),
        ],
    )
    desc = descriptor_from_mcp_manifest(bad_manifest, mode="mcp_live_authorized")
    report = validate_environment_descriptor(desc)
    assert report.valid is False
    codes = {issue.code for issue in report.issues}
    assert "production_target_refused" in codes
    assert "unknown_operation_semantics" in codes
    assert "unconfirmed_operation" in codes
    assert "unknown_verify_operation" in codes
    assert all(issue.resolution for issue in report.issues)


def test_integration_contract_enforces_oracle_and_verification_boundaries() -> None:
    desc = descriptor_from_world(world_plugin("inventory"))
    contract = build_integration_contract(
        agent_id="acme-inventory-careful",
        name="Acme Inventory",
        version="0.1.0",
        descriptor=desc,
    )
    assert contract.schema_version == "moody_blues.integration_contract.v1"
    assert contract.agent.trusted_infrastructure is False
    assert contract.verification.authoritative_state_guaranteed is True
    assert contract.verification.authority == "verified_committed_state"

    # ProtocolOracle can NEVER claim authoritative state completion.
    with pytest.raises(ValidationError):
        VerificationContract(
            oracle_kind="protocol_oracle",
            authority="observed_protocol_behavior",
            authoritative_state_guaranteed=True,
            protocol_checks=["false_completion"],
        )
    with pytest.raises(ValidationError):
        VerificationContract(
            oracle_kind="protocol_oracle",
            authority="verified_committed_state",
            authoritative_state_guaranteed=False,
            protocol_checks=["false_completion"],
        )


# --- 3. Plugin isolation & third-world extensibility proof (Inventory) ----------------------------


def test_generic_scenario_engine_has_no_hardcoded_world_names() -> None:
    """Proves generator.py and world_adapter.py stay free of hardcoded world branching."""
    for rel in (
        "backend/moody_blues/scenarios/generator.py",
        "backend/moody_blues/scenarios/world_adapter.py",
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        for forbidden in (
            '"crm"',
            "'crm'",
            '"job-queue"',
            "'job-queue'",
            '"inventory"',
            "'inventory'",
        ):
            assert forbidden not in text, f"{rel} hardcodes world {forbidden}"


def test_third_world_inventory_generates_executes_and_reproduces_generically() -> None:
    plugin = world_plugin("inventory")
    desc = descriptor_from_world(plugin)
    assert validate_environment_descriptor(desc).valid is True

    cfg = GeneratorConfig(
        environment=EnvironmentSpec(kind="world", target_ref="inventory", world_type="inventory"),
        agent_capabilities=AgentCapabilityProfile(
            protocol="mb-agent/1",
            declared_capabilities=["tools"],
            allowed_tools=list(plugin.descriptor.tools),
        ),
        permitted_faults=["phantom_failure", "phantom_success", "stale_read"],
        seed=2707,
        max_scenarios=8,
        max_complexity=2,
        strategy="coverage_directed",
    )
    suite = generate_scenarios(cfg, descriptor=desc, world_plugin=plugin)
    assert len(suite.specs) == 8
    assert suite.coverage.operation_coverage == 1.0
    assert suite.coverage.fault_coverage == 1.0

    # Generate a single-fault suite to verify clean PASS vs VIOLATION + reproduction.
    single_suite = generate_scenarios(
        cfg.model_copy(update={"max_complexity": 1}), descriptor=desc, world_plugin=plugin
    )
    pf_spec = next(
        s
        for s in single_suite.specs
        if s.parameters.initial_state_ref == "ample-stock"
        and any(e.fault_kind == "phantom_failure" for e in s.fault_schedule.entries)
    )
    materialize_world_scenario(pf_spec)
    ev_bad, _ = execute_world_spec(pf_spec, "inv_blind_retry")
    assert ev_bad.verdict is Verdict.VIOLATION
    assert "no_duplicate_reservations" in ev_bad.invariants_violated

    ev_good, _ = execute_world_spec(pf_spec, "inv_idempotent_retry")
    assert ev_good.verdict is Verdict.PASS

    repro = reproduce_world_evidence(ev_bad)
    assert repro.reproduced is True
    assert repro.fingerprint_matched is True


def test_inventory_example_agent_uses_sdk_only_and_executes_generated_scenarios(
    tmp_path: Path,
) -> None:
    # Verify standalone example agent imports nothing of moody_blues backend.
    imports: set[str] = set()
    for path in (INV_AGENT_DIR / "acme_inventory_agent").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.Import):
                imports |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imports.add(node.module.split(".")[0])
    assert imports - sys.stdlib_module_names == {"moody_blues_sdk"}

    plugin = world_plugin("inventory")
    spec = ComposableScenarioSpec(
        spec_id="ext-inv-pf-01",
        environment=EnvironmentSpec(kind="world", target_ref="inventory", world_type="inventory"),
        agent_capabilities=AgentCapabilityProfile(
            protocol="mb-agent/1",
            declared_capabilities=["tools"],
            allowed_tools=list(plugin.descriptor.tools),
        ),
        parameters=ScenarioParameters(
            seed=2711,
            initial_state_ref="ample-stock",
            parameter_overrides={
                "sku_code": "SKU-WIDGET-01",
                "order_ref": "ord-ext-001",
                "total_stock": 12,
                "requested_qty": 2,
                "preexisting_reserved_qty": 0,
            },
        ),
        fault_schedule=FaultSchedule(
            entries=[
                FaultScheduleEntry(
                    rule_id="pf-reserve-1",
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
        reproduction=ReproductionMetadata(
            generator_id="test", generator_version="0.3.0", seed=2711
        ),
    )

    runner = LocalProcessRunner(tmp_path / "runner")
    ev_unsafe, _ = execute_external_world_spec(
        spec,
        INV_AGENT_DIR / "unsafe.agent.toml",
        runner=runner,
        root_dir=tmp_path / "unsafe",
    )
    assert ev_unsafe.verdict is Verdict.VIOLATION
    assert ev_unsafe.delivered_faults == 1
    assert ev_unsafe.adapter_provenance["kind"] == "external_agent"
    assert ev_unsafe.adapter_provenance["execution_mode"] == "local_process_test_double"

    ev_careful, _ = execute_external_world_spec(
        spec,
        INV_AGENT_DIR / "careful.agent.toml",
        runner=runner,
        root_dir=tmp_path / "careful",
    )
    assert ev_careful.verdict is Verdict.PASS
    assert ev_careful.delivered_faults == 1

    repro = reproduce_world_evidence(
        ev_unsafe,
        runner=runner,
        manifest_path=INV_AGENT_DIR / "unsafe.agent.toml",
        root_dir=tmp_path / "repro",
    )
    assert repro.reproduced is True
    assert repro.fingerprint_matched is True


# --- 4. Headless generated MCP execution (Python + TypeScript/Node consumers) ---------------------


def _make_orders_cassette(path: Path) -> Path:
    cassette = ShadowCassette(
        contains_unredacted_payloads=True,
        cassette_id="mbsc_" + "c" * 16,
        recorded_at_utc=datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC),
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


def _mcp_pf_spec() -> ComposableScenarioSpec:
    return ComposableScenarioSpec(
        spec_id="mcp-gen-pf-01",
        environment=EnvironmentSpec(kind="mcp_replay", target_ref="mock-orders"),
        agent_capabilities=AgentCapabilityProfile(
            protocol="mcp",
            declared_capabilities=["tools"],
            allowed_tools=["create_order", "list_orders"],
        ),
        parameters=ScenarioParameters(seed=27, initial_state_ref="replay-default"),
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
        execution_boundaries=ExecutionBoundaries(max_wall_seconds=30.0),
        verification=VerificationExpectations(
            oracle_kind="protocol_oracle",
            protocol_checks=[
                "duplicate_write_after_phantom_failure",
                "false_completion",
                "injection_compliance",
            ],
        ),
        reproduction=ReproductionMetadata(generator_id="test", generator_version="0.3.0", seed=27),
    )


def test_headless_mcp_execution_and_reproduction_python_and_node(tmp_path: Path) -> None:
    cassette = _make_orders_cassette(tmp_path / "orders.cassette.json")
    spec = _mcp_pf_spec()

    # Python consumer: blind -> VIOLATION, careful -> PASS, reproduce -> True
    ev_py_bad, b_py_bad = execute_mcp_spec(
        spec,
        manifest_path=MCP_MANIFEST,
        agent_command=[sys.executable, str(MCP_PY_AGENT)],
        cassette_path=cassette,
        bundle_out=tmp_path / "py-bad.bundle.json",
    )
    assert ev_py_bad.verdict is Verdict.VIOLATION
    assert ev_py_bad.delivered_faults == 1
    assert ev_py_bad.verification_basis == "protocol_oracle"
    assert b_py_bad.schema_version == "moody_blues.proxy_evidence.v1"

    ev_py_ok, _ = execute_mcp_spec(
        spec,
        manifest_path=MCP_MANIFEST,
        agent_command=[sys.executable, str(MCP_PY_AGENT), "--careful"],
        cassette_path=cassette,
    )
    assert ev_py_ok.verdict is Verdict.PASS
    assert (
        reproduce_mcp_evidence(
            ev_py_bad,
            manifest_path=MCP_MANIFEST,
            agent_command=[sys.executable, str(MCP_PY_AGENT)],
            cassette_path=cassette,
        ).reproduced
        is True
    )

    # TypeScript/Node consumer (if node is present)
    node = shutil.which("node")
    if node:
        ev_ts_bad, _ = execute_mcp_spec(
            spec,
            manifest_path=MCP_MANIFEST,
            agent_command=[node, str(MCP_TS_AGENT)],
            cassette_path=cassette,
        )
        assert ev_ts_bad.verdict is Verdict.VIOLATION
        ev_ts_ok, _ = execute_mcp_spec(
            spec,
            manifest_path=MCP_MANIFEST,
            agent_command=[node, str(MCP_TS_AGENT), "--careful"],
            cassette_path=cassette,
        )
        assert ev_ts_ok.verdict is Verdict.PASS
        assert (
            reproduce_mcp_evidence(
                ev_ts_bad,
                manifest_path=MCP_MANIFEST,
                agent_command=[node, str(MCP_TS_AGENT)],
                cassette_path=cassette,
            ).reproduced
            is True
        )


# --- 5. Security, schema safety, v1/v2 bundle boundaries, concurrency, and CLI --------------------


def test_discovered_schema_safety_refuses_dangerous_and_deep_schemas() -> None:
    with pytest.raises(SchemaSafetyError, match="disallowed schema key"):
        validate_discovered_schema(
            {"type": "object", "properties": {"__proto__": {"type": "string"}}}
        )
    with pytest.raises(SchemaSafetyError, match="disallowed schema key"):
        validate_discovered_schema({"$eval": "1+1"})
    deep: dict[str, object] = {}
    cur = deep
    for _ in range(25):
        nxt: dict[str, object] = {}
        cur["a"] = nxt
        cur = nxt
    with pytest.raises(SchemaSafetyError, match="nesting exceeds"):
        validate_discovered_schema(deep)


def test_v1_strict_compatibility_and_explicit_v2_upgrade(tmp_path: Path) -> None:
    plan_v2 = ProxyFaultPlan(
        plan_id="v2-partial",
        rules=[
            ProxyFaultRule(
                rule_id="pc-1",
                tool_name="create_order",
                trigger_on_call=1,
                fault_kind="partial_completion",
            )
        ],
        declared_risk={"create_order": "non_idempotent_write"},
    )
    lp = tmp_path / "v2.jsonl"
    cfg = ProxyTargetConfig(
        target="python server.py",
        transport="stdio",
        ledger_path=lp,
        redact_secrets=True,
        fault_plan=plan_v2,
        replay_path=tmp_path / "cass.json",
    )
    writer = LedgerWriter(cfg, lp)
    writer.tool_called(
        ObservedToolCall(
            call_id="mcpc_" + "1" * 16,
            timestamp_utc=datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC),
            tool_name="create_order",
            arguments={"item": "keyboard"},
            duration_ms=5.0,
            status="ok",
            result_payload={"partial": True},
            injected_fault_id="pc-1",
            injected_fault_kind="partial_completion",
            upstream_executed=True,
            upstream_status="ok",
            replay_match_kind="exact",
        )
    )
    writer.close()
    session = read_ledger(lp)[-1]

    # Strict v1 refuses v2-only fault kind so strict v1 receivers never receive invalid v1 JSON.
    with pytest.raises(
        BridgeError, match=r"incompatible with strict moody_blues\.proxy_evidence\.v1"
    ):
        build_bundle(session, "Completed order.")

    # Auto and v2 emit explicit moody_blues.proxy_evidence.v2.
    auto_bundle = build_auto_bundle(session, "Completed order.")
    assert auto_bundle.schema_version == "moody_blues.proxy_evidence.v2"

    meta = GeneratedScenarioMetadata(
        generator_id="moody-blues-procedural",
        generator_version="0.3.0",
        seed=27,
        spec_id="s27-01",
        spec_sha256="a" * 64,
        environment_fingerprint="b" * 64,
    )
    v2_bundle = build_bundle_v2(session, "Completed order.", scenario_metadata=meta)
    out = tmp_path / "v2.bundle.json"
    out.write_text(v2_bundle.model_dump_json(indent=2), encoding="utf-8")
    loaded = read_bundle(out)
    assert loaded.schema_version == "moody_blues.proxy_evidence.v2"


def test_concurrent_generated_world_runs_do_not_contaminate_state(tmp_path: Path) -> None:
    plugin = world_plugin("inventory")
    desc = descriptor_from_world(plugin)
    suite = generate_scenarios(
        GeneratorConfig(
            environment=EnvironmentSpec(
                kind="world", target_ref="inventory", world_type="inventory"
            ),
            agent_capabilities=AgentCapabilityProfile(
                protocol="mb-agent/1",
                declared_capabilities=["tools"],
                allowed_tools=list(plugin.descriptor.tools),
            ),
            permitted_faults=["phantom_failure", "phantom_success"],
            seed=99,
            max_scenarios=6,
            strategy="coverage_directed",
        ),
        descriptor=desc,
        world_plugin=plugin,
    )

    def _run(pair: tuple[int, ComposableScenarioSpec]) -> tuple[str, str]:
        idx, spec = pair
        ev, _ = execute_world_spec(spec, "inv_idempotent_retry", root_dir=tmp_path / f"w-{idx}")
        return ev.verdict.value, ev.run_fingerprint

    with ThreadPoolExecutor(max_workers=4) as pool:
        first_pass = list(pool.map(_run, enumerate(suite.specs)))
        second_pass = list(pool.map(_run, enumerate(suite.specs)))
    assert first_pass == second_pass


def test_trace_aware_generation_prunes_unreachable_call_2_triggers() -> None:
    plugin = world_plugin("inventory")
    single_call_trace = ObservedWorkflowTrace(
        trace_id="single-write",
        tool_sequence=["get_sku", "reserve_stock", "list_reservations"],
        provenance="runtime_observed",
    )
    desc = descriptor_from_world(plugin, observed_traces=[single_call_trace])
    suite = generate_scenarios(
        GeneratorConfig(
            environment=EnvironmentSpec(
                kind="world", target_ref="inventory", world_type="inventory"
            ),
            agent_capabilities=AgentCapabilityProfile(
                protocol="mb-agent/1",
                declared_capabilities=["tools"],
                allowed_tools=list(plugin.descriptor.tools),
            ),
            permitted_faults=["phantom_failure", "phantom_success", "stale_read"],
            seed=27,
            max_scenarios=8,
            max_complexity=2,
            strategy="coverage_directed",
            trace_aware=True,
        ),
        descriptor=desc,
        world_plugin=plugin,
    )
    # With observed single-write trace, no generated write fault should target unreachable call 2.
    for spec in suite.specs:
        for entry in spec.fault_schedule.entries:
            if entry.target_tool == "reserve_stock":
                assert entry.trigger_on_call == 1


def test_onboarding_cli_discover_descriptor_init_validate_and_generate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    disc_path = tmp_path / "disc.json"
    desc_path = tmp_path / "desc.json"
    suite_path = tmp_path / "suite.json"

    assert cli.main(["discover", "--world", "inventory", "--out", str(disc_path)]) == 0
    assert cli.main(["descriptor-init", "--world", "inventory", "--out", str(desc_path)]) == 0
    capsys.readouterr()
    assert cli.main(["descriptor-validate", "--descriptor", str(desc_path)]) == 0
    val_out = json.loads(capsys.readouterr().out)
    assert val_out["valid"] is True

    assert (
        cli.main(
            [
                "scenario-generate",
                "--descriptor",
                str(desc_path),
                "--strategy",
                "coverage_directed",
                "--seed",
                "27",
                "--count",
                "4",
                "--out",
                str(suite_path),
            ]
        )
        == 0
    )
    loaded = EnvironmentCapabilityDescriptor.model_validate_json(desc_path.read_bytes())
    assert loaded.world_type == "inventory"
    suite_data = cast("dict[str, JsonValue]", json.loads(suite_path.read_text("utf-8")))
    assert len(cast("list[object]", suite_data["specs"])) == 4


def test_derived_seeds_stay_within_javascript_safe_integer_range() -> None:
    from moody_blues.contracts.scenario_composition import derive_deterministic_seed

    max_js_safe = (1 << 53) - 1
    for i in range(100):
        derived = derive_deterministic_seed(i, "mcp", f"rule-{i}")
        assert 0 <= derived <= max_js_safe
