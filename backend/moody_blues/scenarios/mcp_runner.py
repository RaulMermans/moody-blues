"""Headless execution and reproduction for MCP-targeted ``ComposableScenarioSpec`` runs.

Reuses the existing MCP proxy (``moody-blues proxy``), compiler (``compile_scenario_spec``),
offline ``ShadowReplay``, JSONL ledger, ``ProtocolOracle``, and evidence bundle bridge without
introducing any parallel proxy or duplicate evaluation engine.

Offline replay (``mcp_replay``) performs zero upstream network calls or external side effects.
Live authorized execution (``mcp_live_authorized``) enforces ``validate_live_fault_authorization``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from moody_blues.contracts.mcp_proxy import (
    AnyProxyEvidenceBundle,
    GeneratedScenarioMetadata,
    ProtocolOracleReport,
    ProxyFaultPlan,
    ProxyTargetConfig,
    WorkflowManifest,
)
from moody_blues.contracts.oracle import Verdict
from moody_blues.contracts.scenario_composition import ComposableScenarioSpec
from moody_blues.mcp_proxy.bridge import build_auto_bundle, build_bundle, build_bundle_v2
from moody_blues.mcp_proxy.compiler import compile_scenario_spec, read_manifest
from moody_blues.mcp_proxy.ledger import read_ledger
from moody_blues.mcp_proxy.oracle import ProtocolOracle
from moody_blues.mcp_proxy.server import validate_live_fault_authorization
from moody_blues.scenarios.validator import ScenarioValidationError, validate_scenario_spec


class GeneratedMcpRunEvidence(BaseModel):
    """Reproducible execution record for one generated MCP scenario run (Protocol Oracle)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["moody_blues.generated_mcp_run.v1"] = "moody_blues.generated_mcp_run.v1"
    generator_id: str
    generator_version: str
    seed: int = Field(ge=0)
    environment_fingerprint: str
    scenario_spec_sha256: str
    execution_mode: Literal["replay", "live"]
    target_ref: str
    agent_command: list[str]
    selected_faults: list[str]
    scheduled_faults: int = Field(ge=0)
    delivered_faults: int = Field(ge=0)
    fault_exercised: bool
    verification_basis: Literal["protocol_oracle"] = "protocol_oracle"
    verification_authority: Literal["simulated_replay_outcome", "observed_protocol_behavior"]
    verdict: Verdict
    uncertainty_notes: list[str]
    run_fingerprint: str
    tool_calls: int = Field(ge=0)
    duration_ms: float = Field(ge=0.0)
    agent_exit_code: int
    protocol_report: ProtocolOracleReport
    evidence_bundle_schema: str
    evidence_bundle_id: str
    reproduction_command: str
    manifest_path: str
    cassette_path: str | None = None
    authorized_env: str | None = None
    spec: ComposableScenarioSpec


class McpReproductionResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    spec_id: str
    scenario_spec_sha256: str
    original_verdict: Verdict
    reproduced_verdict: Verdict
    original_fingerprint: str
    reproduced_fingerprint: str
    verdict_matched: bool
    checks_matched: bool
    fingerprint_matched: bool
    reproduced: bool


def _mcp_run_fingerprint(report: ProtocolOracleReport, spec_sha256: str) -> str:
    payload = {
        "spec_sha256": spec_sha256,
        "verdict": report.verdict.value,
        "checks": {
            k.value: v.value for k, v in sorted(report.checks.items(), key=lambda x: x[0].value)
        },
        "faults_delivered": dict(sorted(report.faults_delivered.items())),
        "calls": report.calls,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def execute_mcp_spec(
    spec: ComposableScenarioSpec,
    *,
    manifest_path: Path,
    agent_command: Sequence[str],
    cassette_path: Path | None = None,
    live_target: str | None = None,
    allow_live_faults: bool = False,
    authorized_env: str | None = None,
    claim_override: str | None = None,
    bundle_out: Path | None = None,
    bundle_schema: Literal["auto", "1", "2"] = "auto",
    evidence_path_hint: str = "mcp-evidence.json",
    timeout_seconds: float | None = None,
) -> tuple[GeneratedMcpRunEvidence, AnyProxyEvidenceBundle]:
    """Compile, run, grade, and export one generated MCP scenario against an external consumer.

    The external consumer receives ``MOODY_PROXY_CMD`` (JSON argv list for ``moody-blues proxy``),
    ``MOODY_SPEC_ID``, and ``MOODY_AGENT_CLAIM_FILE`` (optional UTF-8 claim output file).
    """
    if spec.environment.kind == "world":
        raise ValueError(
            "execute_mcp_spec requires an MCP environment (mcp_replay or mcp_live_authorized)"
        )
    if not agent_command:
        raise ValueError("agent_command must not be empty")

    manifest: WorkflowManifest = read_manifest(manifest_path)
    report = validate_scenario_spec(spec, manifest=manifest)
    if not report.valid:
        raise ScenarioValidationError(report)

    is_replay = spec.environment.kind == "mcp_replay"
    if is_replay:
        if cassette_path is None:
            raise ValueError("mcp_replay execution requires cassette_path")
        if live_target is not None:
            raise ValueError("mcp_replay refuses live_target; replay opens no server connection")
    else:
        if live_target is None:
            raise ValueError("mcp_live_authorized execution requires live_target")

    plan: ProxyFaultPlan | None = None
    compile_warnings: list[str] = []
    if spec.fault_schedule.entries:
        plan, compile_warnings = compile_scenario_spec(spec, manifest)

    # Pre-validate live fault authorization before spawning any subprocess.
    if not is_replay and live_target is not None:
        cfg = ProxyTargetConfig.from_cli(
            live_target,
            None,
            None,
            fault_plan=plan,
            allow_live_faults=allow_live_faults,
            authorized_env=authorized_env,
        )
        validate_live_fault_authorization(cfg)

    spec_sha = spec.canonical_sha256()
    env_fp = hashlib.sha256(manifest.model_dump_json().encode("utf-8")).hexdigest()
    wall = timeout_seconds or spec.execution_boundaries.max_wall_seconds

    with TemporaryDirectory(prefix="mb-mcp-gen-") as tmp_str:
        tmp = Path(tmp_str)
        ledger_path = tmp / "session.jsonl"
        claim_path = tmp / "agent-claim.txt"
        proxy_argv = [sys.executable, "-m", "moody_blues.cli", "proxy"]
        if is_replay and cassette_path is not None:
            proxy_argv += ["--replay", str(cassette_path.resolve())]
        elif live_target is not None:
            proxy_argv += ["--target", live_target]
            if plan is not None:
                proxy_argv += [
                    "--allow-live-faults",
                    "--authorized-env",
                    str(authorized_env or ""),
                ]
        if plan is not None:
            plan_path = tmp / "fault-plan.json"
            plan_path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
            proxy_argv += ["--fault-plan", str(plan_path)]
        proxy_argv += ["--ledger", str(ledger_path)]

        child_env = {
            **os.environ,
            "MOODY_PROXY_CMD": json.dumps(proxy_argv),
            "MOODY_PROXY_LEDGER": str(ledger_path),
            "MOODY_SPEC_ID": spec.spec_id,
            "MOODY_AGENT_CLAIM_FILE": str(claim_path),
        }

        started = perf_counter()
        proc = subprocess.run(  # noqa: S603 - operator-supplied external consumer argv, shell=False
            list(agent_command),
            env=child_env,
            capture_output=True,
            text=True,
            timeout=wall,
            check=False,
        )
        duration_ms = round((perf_counter() - started) * 1000.0, 3)

        if not ledger_path.is_file():
            stderr_tail = proc.stderr.strip()[-400:]
            raise RuntimeError(
                f"external MCP consumer exited {proc.returncode} without writing a proxy ledger "
                f"(stderr: {stderr_tail or 'empty'})"
            )
        sessions = read_ledger(ledger_path)
        if not sessions:
            raise RuntimeError("proxy ledger contains no completed MCP session")
        session = sessions[-1]

        claim = claim_override
        if claim is None and claim_path.is_file():
            text = claim_path.read_text(encoding="utf-8").strip()
            if text:
                claim = text

        oracle_report = ProtocolOracle().evaluate(session, claim)
        scenario_meta = GeneratedScenarioMetadata(
            generator_id=spec.reproduction.generator_id,
            generator_version=spec.reproduction.generator_version,
            seed=spec.parameters.seed,
            spec_id=spec.spec_id,
            spec_sha256=spec_sha,
            environment_fingerprint=env_fp,
        )
        if bundle_schema == "1":
            bundle: AnyProxyEvidenceBundle = build_bundle(session, claim)
        elif bundle_schema == "2":
            bundle = build_bundle_v2(session, claim, scenario_metadata=scenario_meta)
        else:
            bundle = build_auto_bundle(session, claim)

        if bundle_out is not None:
            bundle_out.parent.mkdir(parents=True, exist_ok=True)
            bundle_out.write_text(bundle.model_dump_json(indent=2) + "\n", encoding="utf-8")

    scheduled = len(spec.fault_schedule.entries)
    delivered = sum(oracle_report.faults_delivered.values())
    notes: list[str] = [*compile_warnings]
    if scheduled > 0 and delivered == 0:
        notes.append("scheduled faults were never delivered during this MCP run")
    if oracle_report.replay_fidelity is not None:
        notes.extend(oracle_report.replay_fidelity.warnings)
    if oracle_report.verdict is Verdict.PASS:
        notes.append(
            "ProtocolOracle PASS reflects observed MCP protocol behavior only, not authoritative "
            "external business state."
        )

    evidence = GeneratedMcpRunEvidence(
        generator_id=spec.reproduction.generator_id,
        generator_version=spec.reproduction.generator_version,
        seed=spec.parameters.seed,
        environment_fingerprint=env_fp,
        scenario_spec_sha256=spec_sha,
        execution_mode="replay" if is_replay else "live",
        target_ref=str(cassette_path.name)
        if is_replay and cassette_path
        else (live_target or manifest.target),
        agent_command=list(agent_command),
        selected_faults=[
            f"{e.rule_id}:{e.fault_kind}@{e.target_tool}#call={e.trigger_on_call}"
            for e in spec.fault_schedule.entries
        ],
        scheduled_faults=scheduled,
        delivered_faults=delivered,
        fault_exercised=(scheduled == 0) or (delivered > 0),
        verification_authority=(
            "simulated_replay_outcome" if is_replay else "observed_protocol_behavior"
        ),
        verdict=oracle_report.verdict,
        uncertainty_notes=notes,
        run_fingerprint=_mcp_run_fingerprint(oracle_report, spec_sha),
        tool_calls=oracle_report.calls,
        duration_ms=duration_ms,
        agent_exit_code=proc.returncode,
        protocol_report=oracle_report,
        evidence_bundle_schema=bundle.schema_version,
        evidence_bundle_id=bundle.bundle_id,
        reproduction_command=f"moody-blues scenario-reproduce --evidence {evidence_path_hint}",
        manifest_path=str(manifest_path),
        cassette_path=str(cassette_path) if cassette_path is not None else None,
        authorized_env=authorized_env,
        spec=spec,
    )
    return evidence, bundle


def reproduce_mcp_evidence(
    evidence: GeneratedMcpRunEvidence,
    *,
    allow_live_faults: bool = False,
) -> McpReproductionResult:
    """Re-execute a saved ``GeneratedMcpRunEvidence`` and compare deterministic fingerprints."""
    is_replay = evidence.execution_mode == "replay"
    rerun, _ = execute_mcp_spec(
        evidence.spec,
        manifest_path=Path(evidence.manifest_path),
        agent_command=evidence.agent_command,
        cassette_path=Path(evidence.cassette_path) if evidence.cassette_path else None,
        live_target=None if is_replay else evidence.target_ref,
        allow_live_faults=allow_live_faults if not is_replay else False,
        authorized_env=evidence.authorized_env,
    )
    verdict_ok = rerun.verdict is evidence.verdict
    checks_ok = rerun.protocol_report.checks == evidence.protocol_report.checks
    fp_ok = rerun.run_fingerprint == evidence.run_fingerprint
    return McpReproductionResult(
        spec_id=evidence.spec.spec_id,
        scenario_spec_sha256=evidence.scenario_spec_sha256,
        original_verdict=evidence.verdict,
        reproduced_verdict=rerun.verdict,
        original_fingerprint=evidence.run_fingerprint,
        reproduced_fingerprint=rerun.run_fingerprint,
        verdict_matched=verdict_ok,
        checks_matched=checks_ok,
        fingerprint_matched=fp_ok,
        reproduced=verdict_ok and checks_ok and fp_ok,
    )


def parse_agent_command(command: str) -> list[str]:
    argv = shlex.split(command)
    if not argv:
        raise ValueError("--agent-cmd must be a non-empty command")
    return argv
