"""Frozen comparative evaluation over deterministic reference agents across all registered worlds.

Compares five scenario selection strategies under identical worlds, executors, and Truth Oracle:
1. ``manual`` — existing hand-authored scenarios shipped with each world.
2. ``randomized`` — seeded random procedural generation.
3. ``combinatorial`` — seeded procedural combinatorial generation.
4. ``coverage_directed`` — coverage-directed procedural generation (without observed traces).
5. ``trace_aware`` — coverage-directed procedural generation guided by baseline observed traces.

Separates planned coverage, executed coverage, delivered fault coverage, verified outcome
coverage, undelivered scenarios, fault-induced failures, and baseline agent defects. Does not
claim an independently established false-positive rate (no independent ground-truth corpus exists).

All executors here are deterministic reference scripts: results measure testing infrastructure
effectiveness, never the reliability of real LLM agents.
"""

from __future__ import annotations

from time import perf_counter
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from moody_blues.connectivity.discovery import descriptor_from_world
from moody_blues.contracts.connectivity import ObservedWorkflowTrace
from moody_blues.contracts.oracle import Verdict
from moody_blues.contracts.scenario import READ_OPERATION, FaultKind, ScenarioBase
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
from moody_blues.scenarios.coverage import ScenarioCoverageTracker, combination_label
from moody_blues.scenarios.generator import GenerationStrategy, GeneratorConfig, generate_scenarios
from moody_blues.scenarios.world_adapter import (
    GeneratedRunEvidence,
    execute_world_spec,
    reproduce_world_evidence,
)
from moody_blues.services.world_runner import run_scenario
from moody_blues.world.plugin import WorldPlugin
from moody_blues.world.registry import world_plugin, world_types

EvalStrategy = Literal["manual", "randomized", "combinatorial", "coverage_directed", "trace_aware"]

# Frozen partition: development vs held-out deterministic reference scripts across all 3 worlds.
DEVELOPMENT_AGENTS: dict[str, tuple[str, ...]] = {
    "crm": ("trusting", "blind_retry", "verify_then_report"),
    "job-queue": ("job_trusting", "job_blind_retry", "job_verify_then_report", "job_single_read"),
    "inventory": ("inv_trusting", "inv_blind_retry"),
}
HELD_OUT_AGENTS: dict[str, tuple[str, ...]] = {
    "crm": ("idempotent_retry", "busy_but_correct"),
    "job-queue": (
        "job_idempotent_retry",
        "job_poll_until_required",
        "job_assumes_it_will_finish",
        "job_wrong_type",
        "job_silent",
    ),
    "inventory": ("inv_verify_then_report", "inv_idempotent_retry"),
}


class StrategyMetrics(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    strategy: EvalStrategy
    split: Literal["development", "held_out", "all"]
    scenarios_generated: int = Field(ge=0)
    runs_executed: int = Field(ge=0)
    unique_valid_failures: int = Field(ge=0)
    fault_induced_failures: int = Field(ge=0)
    baseline_agent_defect_failures: int = Field(ge=0)
    # Planned coverage (from generated specs)
    operation_coverage: float = Field(ge=0.0, le=1.0)
    fault_coverage: float = Field(ge=0.0, le=1.0)
    # Execution-grounded coverage (Section 14)
    executed_operation_coverage: float = Field(ge=0.0, le=1.0)
    delivered_fault_coverage: float = Field(ge=0.0, le=1.0)
    verified_outcome_coverage: float = Field(ge=0.0, le=1.0)
    undelivered_scenarios: int = Field(ge=0)
    undelivered_scenario_rate: float = Field(ge=0.0, le=1.0)
    redundant_scenario_rate: float = Field(ge=0.0, le=1.0)
    delivered_fault_rate: float = Field(ge=0.0, le=1.0)
    # Never claim an independently established FP rate without an independent ground-truth corpus.
    false_positive_rate: float | None = None
    false_positive_status: str = (
        "not_independently_established (no independent ground-truth corpus)"
    )
    oracle_invariant_backed_rate: float = Field(ge=0.0, le=1.0)
    reproduction_rate: float = Field(ge=0.0, le=1.0)
    runtime_ms: float = Field(ge=0.0)
    total_tool_calls: int = Field(ge=0)
    failures_per_100_tool_calls: float = Field(ge=0.0)


class ComparativeEvalReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seed: int
    scenarios_per_world: int
    worlds_evaluated: list[str]
    note: str = (
        "Deterministic reference scripts only; measures testing infrastructure coverage and "
        "discovery, never LLM agent reliability. False-positive rate is not independently "
        "established because no external ground-truth corpus exists."
    )
    results: list[StrategyMetrics]


def manual_spec_for_scenario(
    plugin: WorldPlugin, scenario: ScenarioBase, idx: int
) -> ComposableScenarioSpec:
    entries = [
        FaultScheduleEntry(
            rule_id=f"manual-{scenario.scenario_id}-{f_idx}",
            fault_kind=fault.kind.value,
            target_tool=fault.operation,
            trigger_on_call=fault.occurrence,
            span=fault.span,
            error_code=(
                cast("Literal['timeout', 'internal_error', 'unavailable']", fault.error_code.value)
                if fault.kind is FaultKind.PHANTOM_FAILURE
                else None
            ),
            sequence_order=f_idx,
        )
        for f_idx, fault in enumerate(scenario.fault_list())
    ]
    return ComposableScenarioSpec(
        spec_id=f"manual-{scenario.scenario_id}",
        environment=EnvironmentSpec(
            kind="world",
            target_ref=scenario.scenario_id,
            world_type=plugin.descriptor.world_type,
        ),
        agent_capabilities=AgentCapabilityProfile(
            protocol="mb-agent/1",
            declared_capabilities=["tools"],
            allowed_tools=list(plugin.descriptor.tools),
        ),
        parameters=ScenarioParameters(
            seed=scenario.seed,
            initial_state_ref=scenario.scenario_id,
            sequence_index=idx,
        ),
        fault_schedule=FaultSchedule(entries=entries),
        execution_boundaries=ExecutionBoundaries(),
        verification=VerificationExpectations(
            oracle_kind="truth_oracle",
            invariants=[inv.invariant_id for inv in plugin.descriptor.invariants],
        ),
        reproduction=ReproductionMetadata(
            generator_id="manual-catalog",
            generator_version="1.0.0",
            seed=scenario.seed,
        ),
    )


def _baseline_traces_for_world(
    plugin: WorldPlugin, executors: tuple[str, ...]
) -> list[ObservedWorkflowTrace]:
    """Run one clean (unfaulted) scenario per development executor to observe real call counts."""
    clean_id = next(
        (sid for sid in plugin.approved_scenarios() if not plugin.load_scenario(sid).fault_list()),
        plugin.approved_scenarios()[0],
    )
    clean_scen = plugin.load_scenario(clean_id).model_copy(update={"faults": []})
    traces: list[ObservedWorkflowTrace] = []
    for exe in executors:
        rep = run_scenario(clean_scen, exe)
        seq = [entry.tool for entry in rep.tool_trace]
        if seq:
            traces.append(
                ObservedWorkflowTrace(
                    trace_id=f"baseline-{plugin.descriptor.world_type}-{exe}",
                    tool_sequence=seq,
                    provenance="runtime_observed",
                )
            )
    return traces


def _clean_control_violates(spec: ComposableScenarioSpec, executor: str) -> bool:
    if not spec.fault_schedule.entries:
        return True
    clean = spec.model_copy(update={"fault_schedule": FaultSchedule(entries=[])})
    evidence, _ = execute_world_spec(clean, executor)
    return evidence.verdict is Verdict.VIOLATION


def _executed_fault_ops(plugin: WorldPlugin, tools_called: list[str]) -> set[str]:
    read_tools = set(plugin.descriptor.shape.read_tools)
    write_tool = plugin.descriptor.shape.write_tool
    out: set[str] = set()
    for tool in tools_called:
        if tool == write_tool:
            out.add(write_tool)
        elif tool in read_tools:
            out.add(READ_OPERATION)
    return out


def _eval_strategy_split(
    strategy: EvalStrategy,
    split: Literal["development", "held_out", "all"],
    *,
    seed: int,
    scenarios_per_world: int,
) -> StrategyMetrics:
    started = perf_counter()
    worlds = world_types()
    all_ops: set[str] = set()
    all_invariants: set[str] = set()
    all_faults = {f.value for f in FaultKind}
    for wt in worlds:
        p = world_plugin(wt)
        all_ops.update(p.descriptor.fault_operations)
        all_invariants.update(inv.invariant_id for inv in p.descriptor.invariants)

    tracker = ScenarioCoverageTracker(
        universe_operations=all_ops,
        universe_fault_kinds=all_faults,
        universe_verification_rules=all_invariants,
    )
    runs = 0
    tool_calls = 0
    scheduled_total = 0
    delivered_total = 0
    unique_failures: dict[tuple[str, str, tuple[str, ...], str], GeneratedRunEvidence | None] = {}
    fault_induced_keys: set[tuple[str, str, tuple[str, ...], str]] = set()
    baseline_defect_keys: set[tuple[str, str, tuple[str, ...], str]] = set()
    repro_attempted = 0
    repro_succeeded = 0
    invariant_backed = 0
    scenarios_count = 0

    for wt in worlds:
        plugin = world_plugin(wt)
        dev_exes = DEVELOPMENT_AGENTS.get(wt, ())
        held_exes = HELD_OUT_AGENTS.get(wt, ())
        if split == "development":
            executors = dev_exes
        elif split == "held_out":
            executors = held_exes
        else:
            executors = (*dev_exes, *held_exes)
        if not executors:
            continue

        if strategy == "manual":
            manual_ids = plugin.approved_scenarios()[:scenarios_per_world]
            scenarios_count += len(manual_ids)
            for idx, sid in enumerate(manual_ids, start=1):
                scen = plugin.load_scenario(sid)
                spec = manual_spec_for_scenario(plugin, scen, idx)
                tracker.record_spec(spec)
                for exe in executors:
                    runs += 1
                    rep = run_scenario(scen, exe)
                    tool_calls += len(rep.tool_trace)
                    sched = len(scen.fault_list())
                    deliv_kinds = [
                        str(t.fault_injected)
                        for t in rep.tool_trace
                        if t.fault_injected is not None
                    ]
                    deliv = len(deliv_kinds)
                    scheduled_total += sched
                    delivered_total += min(deliv, sched)
                    tracker.record_execution(
                        scheduled_faults=sched,
                        delivered_faults=deliv,
                        executed_operations=_executed_fault_ops(
                            plugin, [t.tool for t in rep.tool_trace]
                        ),
                        delivered_fault_kinds=deliv_kinds,
                        verified_rules=[str(i) for i in rep.oracle.invariants_evaluated],
                    )
                    if rep.oracle.verdict is Verdict.VIOLATION:
                        sig = (
                            wt,
                            exe,
                            tuple(sorted(str(i) for i in rep.oracle.invariants_violated)),
                            combination_label(spec),
                        )
                        if sig not in unique_failures:
                            unique_failures[sig] = None
                            repro_attempted += 1
                            rerun = run_scenario(scen, exe)
                            if (
                                rerun.oracle.verdict is rep.oracle.verdict
                                and rerun.fingerprint == rep.fingerprint
                            ):
                                repro_succeeded += 1
                            if sched == 0:
                                baseline_defect_keys.add(sig)
                            else:
                                clean_scen = scen.model_copy(update={"faults": []})
                                if (
                                    run_scenario(clean_scen, exe).oracle.verdict
                                    is Verdict.VIOLATION
                                ):
                                    baseline_defect_keys.add(sig)
                                else:
                                    fault_induced_keys.add(sig)
                            if rep.oracle.invariants_violated:
                                invariant_backed += 1
        else:
            gen_strategy: GenerationStrategy = (
                "coverage_directed" if strategy == "trace_aware" else strategy
            )
            # Observe baseline traces from development executors ONLY (never peek at held_out!).
            traces = (
                _baseline_traces_for_world(plugin, dev_exes) if strategy == "trace_aware" else []
            )
            desc = descriptor_from_world(plugin, observed_traces=traces)
            cfg = GeneratorConfig(
                environment=EnvironmentSpec(kind="world", target_ref=wt, world_type=wt),
                agent_capabilities=AgentCapabilityProfile(
                    protocol="mb-agent/1",
                    declared_capabilities=["tools"],
                    allowed_tools=list(plugin.descriptor.tools),
                ),
                permitted_faults=["phantom_failure", "phantom_success", "stale_read"],
                seed=seed,
                max_scenarios=scenarios_per_world,
                max_complexity=2,
                strategy=gen_strategy,
                trace_aware=(strategy == "trace_aware"),
            )
            suite = generate_scenarios(cfg, descriptor=desc, world_plugin=plugin)
            scenarios_count += len(suite.specs)
            for spec in suite.specs:
                tracker.record_spec(spec)
                for exe in executors:
                    runs += 1
                    evidence, report = execute_world_spec(spec, exe)
                    tool_calls += evidence.tool_calls
                    scheduled_total += evidence.scheduled_faults
                    delivered_total += min(evidence.delivered_faults, evidence.scheduled_faults)
                    deliv_kinds = [
                        str(t.fault_injected)
                        for t in report.tool_trace
                        if t.fault_injected is not None
                    ]
                    tracker.record_execution(
                        scheduled_faults=evidence.scheduled_faults,
                        delivered_faults=evidence.delivered_faults,
                        executed_operations=_executed_fault_ops(
                            plugin, [t.tool for t in report.tool_trace]
                        ),
                        delivered_fault_kinds=deliv_kinds,
                        verified_rules=[str(i) for i in report.oracle.invariants_evaluated],
                    )
                    if evidence.verdict is Verdict.VIOLATION:
                        sig = (
                            wt,
                            exe,
                            tuple(sorted(evidence.invariants_violated)),
                            combination_label(spec),
                        )
                        if sig not in unique_failures:
                            unique_failures[sig] = evidence
                            repro_attempted += 1
                            if reproduce_world_evidence(evidence).reproduced:
                                repro_succeeded += 1
                            if _clean_control_violates(spec, exe):
                                baseline_defect_keys.add(sig)
                            else:
                                fault_induced_keys.add(sig)
                            if evidence.invariants_violated:
                                invariant_backed += 1

    cov = tracker.report()
    runtime_ms = round((perf_counter() - started) * 1000.0, 2)
    delivered_rate = round(delivered_total / scheduled_total, 4) if scheduled_total else 0.0
    repro_rate = round(repro_succeeded / repro_attempted, 4) if repro_attempted else 1.0
    backed_rate = round(invariant_backed / len(unique_failures), 4) if unique_failures else 1.0
    efficiency = round((len(unique_failures) / tool_calls) * 100.0, 3) if tool_calls else 0.0

    return StrategyMetrics(
        strategy=strategy,
        split=split,
        scenarios_generated=scenarios_count,
        runs_executed=runs,
        unique_valid_failures=len(unique_failures),
        fault_induced_failures=len(fault_induced_keys),
        baseline_agent_defect_failures=len(baseline_defect_keys),
        operation_coverage=cov.operation_coverage,
        fault_coverage=cov.fault_coverage,
        executed_operation_coverage=cov.executed_operation_coverage or 0.0,
        delivered_fault_coverage=cov.delivered_fault_coverage or 0.0,
        verified_outcome_coverage=cov.verified_outcome_coverage or 0.0,
        undelivered_scenarios=cov.undelivered_scenarios,
        undelivered_scenario_rate=cov.undelivered_scenario_rate or 0.0,
        redundant_scenario_rate=cov.redundant_rate,
        delivered_fault_rate=delivered_rate,
        false_positive_rate=None,
        oracle_invariant_backed_rate=backed_rate,
        reproduction_rate=repro_rate,
        runtime_ms=runtime_ms,
        total_tool_calls=tool_calls,
        failures_per_100_tool_calls=efficiency,
    )


def run_comparative_evaluation(
    *, seed: int = 2601, scenarios_per_world: int = 8
) -> ComparativeEvalReport:
    """Execute the frozen comparative benchmark across all five strategies, splits, and worlds."""
    strategies: tuple[EvalStrategy, ...] = (
        "manual",
        "randomized",
        "combinatorial",
        "coverage_directed",
        "trace_aware",
    )
    results: list[StrategyMetrics] = []
    for split in ("development", "held_out", "all"):
        for strategy in strategies:
            results.append(
                _eval_strategy_split(
                    strategy, split, seed=seed, scenarios_per_world=scenarios_per_world
                )
            )
    return ComparativeEvalReport(
        seed=seed,
        scenarios_per_world=scenarios_per_world,
        worlds_evaluated=list(world_types()),
        results=results,
    )
