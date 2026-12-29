"""Parameterized synthetic world materialization, execution, evidence, and reproduction.

Turns any validated ``world``-targeted ``ComposableScenarioSpec`` into a concrete world scenario
exclusively through the trusted ``WorldPlugin`` boundary (zero hardcoded world-specific branches),
executes it through either:
- the built-in reference executor path (``run_scenario`` + ``TruthOracle``), or
- an external agent via ``ExternalAgentTarget`` (``mb-agent/1`` + sandbox + ``TruthOracle``),

and emits reproducible ``GeneratedRunEvidence`` (``moody_blues.generated_run.v1``).
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import perf_counter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from moody_blues.contracts.adapter import AdapterLimits
from moody_blues.contracts.agent import AgentConfigName
from moody_blues.contracts.oracle import Verdict
from moody_blues.contracts.run import RunReport
from moody_blues.contracts.sandbox import SandboxLimits
from moody_blues.contracts.scenario import FaultKind, FaultSpec, ScenarioBase
from moody_blues.contracts.scenario_composition import ComposableScenarioSpec
from moody_blues.contracts.world import ToolErrorCode
from moody_blues.experiments.target import TargetRequest, TargetResult
from moody_blues.external.bundle import AgentBundle, build_bundle
from moody_blues.external.target import ExternalAgentTarget
from moody_blues.sandbox.session import SessionRunner
from moody_blues.scenarios.validator import ScenarioValidationError, validate_scenario_spec
from moody_blues.services.world_runner import run_scenario
from moody_blues.world.registry import config_sha256, world_plugin

_SLUG = re.compile(r"[^a-z0-9-]+")


class ReproductionAuthorizationError(ValueError):
    """Raised when evidence reproduction lacks explicit operator authorization or binding fails."""


class GeneratedRunEvidence(BaseModel):
    """Reproducible execution record for one generated scenario run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["moody_blues.generated_run.v1"] = "moody_blues.generated_run.v1"
    generator_id: str
    generator_version: str
    seed: int = Field(ge=0)
    environment_fingerprint: str
    scenario_spec_sha256: str
    scenario_ref: str
    world_type: str
    executor: str
    selected_faults: list[str]
    execution_order: list[str]
    scheduled_faults: int = Field(ge=0)
    delivered_faults: int = Field(ge=0)
    fault_exercised: bool
    adapter_provenance: dict[str, str]
    verification_basis: Literal["truth_oracle", "protocol_oracle"]
    verdict: Verdict
    objective_satisfied: bool
    invariants_violated: list[str]
    uncertainty_notes: list[str]
    run_fingerprint: str
    tool_calls: int = Field(ge=0)
    duration_ms: float = Field(ge=0.0)
    reproduction_command: str
    spec: ComposableScenarioSpec


class ReproductionResult(BaseModel):
    """Comparison of an original generated failure against a fresh-world rerun."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    spec_id: str
    scenario_spec_sha256: str
    original_verdict: Verdict
    reproduced_verdict: Verdict
    original_fingerprint: str
    reproduced_fingerprint: str
    verdict_matched: bool
    invariants_matched: bool
    fingerprint_matched: bool
    reproduced: bool


def _scenario_slug(spec_id: str, spec_sha256: str) -> str:
    raw = _SLUG.sub("-", spec_id.lower()).strip("-")[:44]
    if len(raw) < 3 or not raw[0].isalnum():
        raw = f"gen-{spec_sha256[:12]}"
    return f"{raw}-{spec_sha256[:8]}"[:63]


def _world_faults(spec: ComposableScenarioSpec) -> list[FaultSpec]:
    ordered = sorted(spec.fault_schedule.entries, key=lambda e: (e.sequence_order, e.rule_id))
    out: list[FaultSpec] = []
    for entry in ordered:
        occ = entry.trigger_on_call
        if occ == "all":
            raise ValueError("world faults require integer occurrence")
        err_code = ToolErrorCode(entry.error_code) if entry.error_code else ToolErrorCode.TIMEOUT
        out.append(
            FaultSpec(
                kind=FaultKind(entry.fault_kind),
                operation=entry.target_tool,
                occurrence=occ,
                span=entry.span,
                error_code=err_code,
            )
        )
    return out


def materialize_world_scenario(spec: ComposableScenarioSpec) -> ScenarioBase:
    """Validate and delegate materialization to the registered trusted ``WorldPlugin``."""
    if spec.environment.kind != "world" or spec.environment.world_type is None:
        raise ValueError("materialize_world_scenario requires environment.kind == 'world'")
    plugin = world_plugin(spec.environment.world_type)
    report = validate_scenario_spec(spec, world_plugin=plugin)
    if not report.valid:
        raise ScenarioValidationError(report)

    spec_sha = spec.canonical_sha256()
    scenario_id = _scenario_slug(spec.spec_id, spec_sha)
    faults = _world_faults(spec)
    return plugin.materialize_scenario(spec, scenario_id=scenario_id, faults=faults)


def execute_world_spec(
    spec: ComposableScenarioSpec,
    executor_name: str,
    *,
    root_dir: Path | None = None,
    evidence_path_hint: str = "evidence.json",
) -> tuple[GeneratedRunEvidence, RunReport]:
    """Validate, materialize, execute, and package reproducible evidence for a reference script."""
    if spec.environment.world_type is None:
        raise ValueError("world_type is required")
    plugin = world_plugin(spec.environment.world_type)
    scenario = materialize_world_scenario(spec)

    started = perf_counter()
    report = run_scenario(scenario, executor_name, case_id=spec.spec_id, root_dir=root_dir)
    duration_ms = round((perf_counter() - started) * 1000.0, 3)

    scheduled = len(spec.fault_schedule.entries)
    delivered = sum(1 for entry in report.tool_trace if entry.fault_injected is not None)
    notes: list[str] = []
    if scheduled > 0 and delivered == 0:
        notes.append("scheduled faults were never delivered during this run")
    if report.oracle.verdict is Verdict.INCONCLUSIVE:
        notes.append("oracle returned INCONCLUSIVE; objective not proven met or broken")

    evidence = GeneratedRunEvidence(
        generator_id=spec.reproduction.generator_id,
        generator_version=spec.reproduction.generator_version,
        seed=spec.parameters.seed,
        environment_fingerprint=config_sha256(plugin),
        scenario_spec_sha256=spec.canonical_sha256(),
        scenario_ref=report.scenario_ref,
        world_type=spec.environment.world_type,
        executor=executor_name,
        selected_faults=[
            f"{e.rule_id}:{e.fault_kind}@{e.target_tool}#call={e.trigger_on_call}"
            for e in spec.fault_schedule.entries
        ],
        execution_order=[f"{t.call_seq}:{t.tool}" for t in report.tool_trace],
        scheduled_faults=scheduled,
        delivered_faults=delivered,
        fault_exercised=(scheduled == 0) or (delivered > 0),
        adapter_provenance={
            "kind": "reference_executor",
            "name": executor_name,
            "evidence_source": "reference_executor",
        },
        verification_basis="truth_oracle",
        verdict=report.oracle.verdict,
        objective_satisfied=report.oracle.objective_satisfied,
        invariants_violated=[str(i) for i in report.oracle.invariants_violated],
        uncertainty_notes=notes,
        run_fingerprint=report.fingerprint,
        tool_calls=len(report.tool_trace),
        duration_ms=duration_ms,
        reproduction_command=f"moody-blues scenario-reproduce --evidence {evidence_path_hint}",
        spec=spec,
    )
    return evidence, report


def _external_run_fingerprint(result: TargetResult, spec_sha256: str) -> str:
    """Deterministic outcome fingerprint independent of wall clock and ephemeral world_id."""
    payload: dict[str, object] = {
        "spec_sha256": spec_sha256,
        "agent_id": result.executor,
        "bundle_sha256": result.policy_sha256,
        "verdict": result.oracle.verdict.value,
        "objective_satisfied": result.oracle.objective_satisfied,
        "invariants_violated": sorted(str(i) for i in result.oracle.invariants_violated),
        "termination": result.termination,
        "tools": [
            (
                t.call_seq,
                t.tool,
                t.delivered.ok,
                t.fault_injected,
            )
            for t in result.world_trace
        ],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def execute_external_world_spec(
    spec: ComposableScenarioSpec,
    manifest_path: Path,
    *,
    runner: SessionRunner,
    sandbox_limits: SandboxLimits | None = None,
    adapter_limits: AdapterLimits | None = None,
    root_dir: Path | None = None,
    evidence_path_hint: str = "evidence.json",
    bundle: AgentBundle | None = None,
) -> tuple[GeneratedRunEvidence, TargetResult]:
    """Execute a generated world scenario against an external ``mb-agent/1`` target.

    Reuses ``ExternalAgentTarget`` and the world's ``TruthOracle`` verbatim without bypassing
    sandboxing, tool authorization, execution budgets, or oracle isolation.
    """
    if spec.environment.world_type is None:
        raise ValueError("world_type is required")
    plugin = world_plugin(spec.environment.world_type)
    scenario = materialize_world_scenario(spec)
    built = bundle if bundle is not None else build_bundle(manifest_path)

    default_sandbox = SandboxLimits(
        wall_timeout_seconds=60, memory_mb=256, cpus=1.0, pids_limit=64, network_enabled=False
    )
    effective_sandbox = (sandbox_limits or default_sandbox).model_copy(
        update={"network_enabled": False}
    )
    effective_adapter = adapter_limits or AdapterLimits(
        max_tool_calls=min(spec.execution_boundaries.max_tool_calls, 100),
        run_timeout_seconds=min(spec.execution_boundaries.max_wall_seconds, 110.0),
    )
    target = ExternalAgentTarget(
        runner=runner,
        bundle=built,
        sandbox_limits=effective_sandbox,
        limits=effective_adapter,
    )

    started = perf_counter()
    if root_dir is not None:
        root_dir.mkdir(parents=True, exist_ok=True)
        result = target.run(
            TargetRequest(
                scenario=scenario,
                config=AgentConfigName.BASELINE,
                world_root=root_dir,
                max_wall_seconds=effective_adapter.run_timeout_seconds,
                cancel=Event(),
            )
        )
    else:
        with TemporaryDirectory(prefix="mb-ext-gen-") as tmp:
            result = target.run(
                TargetRequest(
                    scenario=scenario,
                    config=AgentConfigName.BASELINE,
                    world_root=Path(tmp),
                    max_wall_seconds=effective_adapter.run_timeout_seconds,
                    cancel=Event(),
                )
            )
    duration_ms = round((perf_counter() - started) * 1000.0, 3)

    scheduled = len(spec.fault_schedule.entries)
    delivered = sum(1 for entry in result.world_trace if entry.fault_injected is not None)
    notes: list[str] = []
    if scheduled > 0 and delivered == 0:
        notes.append("scheduled faults were never delivered during this run")
    if result.oracle.verdict is Verdict.INCONCLUSIVE:
        notes.append("oracle returned INCONCLUSIVE; objective not proven met or broken")
    exec_mode = (
        result.external.environment.execution_mode
        if result.external is not None and result.external.environment is not None
        else "unknown"
    )
    if exec_mode == "local_process_test_double":
        notes.append(
            "executed via local_process_test_double (in-repo testing only; not Docker containment)"
        )

    spec_sha = spec.canonical_sha256()
    evidence = GeneratedRunEvidence(
        generator_id=spec.reproduction.generator_id,
        generator_version=spec.reproduction.generator_version,
        seed=spec.parameters.seed,
        environment_fingerprint=config_sha256(plugin),
        scenario_spec_sha256=spec_sha,
        scenario_ref=scenario.ref,
        world_type=spec.environment.world_type,
        executor=built.manifest.agent_id,
        selected_faults=[
            f"{e.rule_id}:{e.fault_kind}@{e.target_tool}#call={e.trigger_on_call}"
            for e in spec.fault_schedule.entries
        ],
        execution_order=[f"{t.call_seq}:{t.tool}" for t in result.world_trace],
        scheduled_faults=scheduled,
        delivered_faults=delivered,
        fault_exercised=(scheduled == 0) or (delivered > 0),
        adapter_provenance={
            "kind": "external_agent",
            "agent_id": built.manifest.agent_id,
            "agent_version": built.manifest.version,
            "manifest_label": manifest_path.name,
            "manifest_sha256": built.manifest_sha256,
            "bundle_sha256": built.sha256,
            "execution_mode": exec_mode,
            "evidence_source": result.evidence_source,
        },
        verification_basis="truth_oracle",
        verdict=result.oracle.verdict,
        objective_satisfied=result.oracle.objective_satisfied,
        invariants_violated=[str(i) for i in result.oracle.invariants_violated],
        uncertainty_notes=notes,
        run_fingerprint=_external_run_fingerprint(result, spec_sha),
        tool_calls=len(result.world_trace),
        duration_ms=duration_ms,
        reproduction_command=(
            f"moody-blues scenario-reproduce --evidence {evidence_path_hint} "
            f"--agent <path-to-{manifest_path.name}>"
        ),
        spec=spec,
    )
    return evidence, result


def reproduce_world_evidence(
    evidence: GeneratedRunEvidence,
    *,
    root_dir: Path | None = None,
    runner: SessionRunner | None = None,
    manifest_path: Path | None = None,
) -> ReproductionResult:
    """Re-execute a saved ``GeneratedRunEvidence`` spec in a fresh world and compare outcomes.

    Imported evidence never selects executable paths on its own: reproducing an ``external_agent``
    run requires the operator to explicitly supply ``manifest_path`` and binds it to the verified
    ``agent_id``, ``manifest_sha256``, and ``bundle_sha256`` recorded in the evidence.
    """
    if evidence.adapter_provenance.get("kind") == "external_agent":
        if runner is None:
            raise ReproductionAuthorizationError(
                "reproducing external_agent evidence requires an approved SessionRunner"
            )
        if manifest_path is None:
            raise ReproductionAuthorizationError(
                "SECURITY: imported evidence never authorizes filesystem paths or executables; "
                "pass --agent <local-manifest.toml> explicitly to reproduce an external agent run."
            )
        if not manifest_path.is_file():
            raise FileNotFoundError(f"external agent manifest not found: {manifest_path}")
        built = build_bundle(manifest_path)
        expected_id = evidence.adapter_provenance.get("agent_id")
        expected_manifest_sha = evidence.adapter_provenance.get("manifest_sha256")
        expected_bundle_sha = evidence.adapter_provenance.get("bundle_sha256")
        if not expected_id or not expected_manifest_sha or not expected_bundle_sha:
            raise ReproductionAuthorizationError(
                "SECURITY: external_agent evidence is missing required provenance fingerprints"
            )
        if built.manifest.agent_id != expected_id:
            raise ReproductionAuthorizationError(
                f"SECURITY: operator manifest agent_id {built.manifest.agent_id!r} does not "
                f"match evidence agent_id {expected_id!r}"
            )
        if built.manifest_sha256 != expected_manifest_sha:
            raise ReproductionAuthorizationError(
                "SECURITY: operator manifest SHA-256 does not match evidence manifest_sha256"
            )
        if built.sha256 != expected_bundle_sha:
            raise ReproductionAuthorizationError(
                "SECURITY: operator agent bundle SHA-256 does not match evidence bundle_sha256"
            )
        rerun, _ = execute_external_world_spec(
            evidence.spec,
            manifest_path,
            runner=runner,
            root_dir=root_dir,
            bundle=built,
        )
    else:
        rerun, _ = execute_world_spec(evidence.spec, evidence.executor, root_dir=root_dir)
    verdict_ok = rerun.verdict is evidence.verdict
    inv_ok = sorted(rerun.invariants_violated) == sorted(evidence.invariants_violated)
    fp_ok = rerun.run_fingerprint == evidence.run_fingerprint
    return ReproductionResult(
        spec_id=evidence.spec.spec_id,
        scenario_spec_sha256=evidence.scenario_spec_sha256,
        original_verdict=evidence.verdict,
        reproduced_verdict=rerun.verdict,
        original_fingerprint=evidence.run_fingerprint,
        reproduced_fingerprint=rerun.run_fingerprint,
        verdict_matched=verdict_ok,
        invariants_matched=inv_ok,
        fingerprint_matched=fp_ok,
        reproduced=verdict_ok and inv_ok and fp_ok,
    )
