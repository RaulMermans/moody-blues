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
from moody_blues.contracts.world import ToolError, ToolErrorCode, ToolResponse
from moody_blues.experiments.target import TargetRequest, TargetResult
from moody_blues.external.bundle import AgentBundle, build_bundle
from moody_blues.external.target import ExternalAgentTarget
from moody_blues.sandbox.session import SessionRunner
from moody_blues.scenarios.validator import ScenarioValidationError, validate_scenario_spec
from moody_blues.services.world_runner import execute_in_world
from moody_blues.world.plugin import WorldPlugin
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
    executed_operations: list[str] = Field(default_factory=list[str])
    scheduled_faults: int = Field(ge=0)
    delivered_faults: int = Field(ge=0)
    delivered_fault_kinds: list[str] = Field(default_factory=list[str])
    delivered_fault_rules: list[str] = Field(default_factory=list[str])
    fault_exercised: bool
    trust_model: Literal["trusted_world_engine", "isolated_sandbox"] = "trusted_world_engine"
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


def _observed_world_faults(
    spec: ComposableScenarioSpec,
    plugin: WorldPlugin,
    trace: list[object],
) -> tuple[list[str], list[str], list[str]]:
    """Extract observed operations, delivered fault kinds, and delivered rule IDs from trace."""
    read_tools = set(plugin.descriptor.shape.read_tools)
    ops: set[str] = set()
    kinds: set[str] = set()
    rules: set[str] = set()
    for entry in trace:
        tool = str(getattr(entry, "tool", ""))
        if tool:
            ops.add(tool)
        fault = getattr(entry, "fault_injected", None)
        if fault is None:
            continue
        fault_str = fault.value if hasattr(fault, "value") else str(fault)
        kinds.add(fault_str)
        matched_any = False
        for rule in spec.fault_schedule.entries:
            if rule.fault_kind != fault_str:
                continue
            if rule.target_tool == tool or (rule.target_tool == "read" and tool in read_tools):
                rules.add(rule.rule_id)
                matched_any = True
        if not matched_any:
            rules.add(f"{tool}:{fault_str}")
    return sorted(ops), sorted(kinds), sorted(rules)


class _CappedGatewayProxy:
    """Hard-enforces ``max_tool_calls`` on trusted world reference executors."""

    def __init__(self, inner: object, max_tool_calls: int) -> None:
        self._inner = inner
        self._max = max(1, max_tool_calls)
        self._calls = 0

    def __getattr__(self, name: str) -> object:
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def _wrapped(*args: object, **kwargs: object) -> object:
            if self._calls >= self._max:
                raw_tool = args[0] if args else kwargs.get("tool", "unknown")
                tool_name = str(getattr(raw_tool, "value", raw_tool))
                return ToolResponse(
                    call_id=f"cap_{self._calls + 1:04d}",
                    tool=tool_name,
                    ok=False,
                    error=ToolError(
                        code=ToolErrorCode.VALIDATION_ERROR,
                        message=f"campaign tool-call budget exhausted ({self._max})",
                        retryable=False,
                    ),
                )
            self._calls += 1
            return attr(*args, **kwargs)

        return _wrapped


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
    world = plugin.create_run(scenario, root_dir=root_dir)
    try:
        # Enforce spec.execution_boundaries.max_tool_calls hard on reference scripts.
        orig_gateway = world.gateway
        capped = _CappedGatewayProxy(orig_gateway, spec.execution_boundaries.max_tool_calls)

        class _CappedWorldView:
            def __getattr__(self, name: str) -> object:
                if name == "gateway":
                    return capped
                return getattr(world, name)

        report = execute_in_world(
            _CappedWorldView(),  # type: ignore[arg-type]
            executor_name,
            case_id=spec.spec_id,
        )
    finally:
        world.close(remove=True)
    duration_ms = round((perf_counter() - started) * 1000.0, 3)

    scheduled = len(spec.fault_schedule.entries)
    delivered = sum(1 for entry in report.tool_trace if entry.fault_injected is not None)
    exec_ops, deliv_kinds, deliv_rules = _observed_world_faults(
        spec, plugin, list(report.tool_trace)
    )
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
        executed_operations=exec_ops,
        scheduled_faults=scheduled,
        delivered_faults=delivered,
        delivered_fault_kinds=deliv_kinds,
        delivered_fault_rules=deliv_rules,
        fault_exercised=(scheduled == 0) or (delivered > 0),
        trust_model="trusted_world_engine",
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
    exec_ops, deliv_kinds, deliv_rules = _observed_world_faults(
        spec, plugin, list(result.world_trace)
    )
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
        executed_operations=exec_ops,
        scheduled_faults=scheduled,
        delivered_faults=delivered,
        delivered_fault_kinds=deliv_kinds,
        delivered_fault_rules=deliv_rules,
        fault_exercised=(scheduled == 0) or (delivered > 0),
        trust_model=(
            "trusted_world_engine"
            if exec_mode == "local_process_test_double"
            else "isolated_sandbox"
        ),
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
