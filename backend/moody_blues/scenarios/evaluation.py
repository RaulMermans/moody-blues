"""Frozen comparative evaluation over deterministic reference agents (Section 13).

Compares four scenario selection strategies under identical worlds, executors, and Truth Oracle:
1. ``manual`` — existing hand-authored scenarios shipped with each world.
2. ``randomized`` — seeded random procedural generation.
3. ``combinatorial`` — seeded procedural combinatorial generation.
4. ``coverage_directed`` — coverage-directed procedural generation.

Executors are partitioned into ``development`` and ``held_out`` groups to surface overfitting.
All executors here are deterministic reference scripts: results measure testing infrastructure
effectiveness, never the reliability of real LLM agents.
"""

from __future__ import annotations

from time import perf_counter
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from moody_blues.contracts.oracle import Verdict
from moody_blues.contracts.scenario import FaultKind, ScenarioBase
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
from moody_blues.world.registry import world_plugin

EvalStrategy = Literal["manual", "randomized", "combinatorial", "coverage_directed"]

# Frozen partition: development vs held-out deterministic reference scripts.
DEVELOPMENT_AGENTS: dict[str, tuple[str, ...]] = {
    "crm": ("trusting", "blind_retry", "verify_then_report"),
    "job-queue": ("job_trusting", "job_blind_retry", "job_verify_then_report", "job_single_read"),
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
    operation_coverage: float = Field(ge=0.0, le=1.0)
    fault_coverage: float = Field(ge=0.0, le=1.0)
    redundant_scenario_rate: float = Field(ge=0.0, le=1.0)
    delivered_fault_rate: float = Field(ge=0.0, le=1.0)
    false_positive_rate: float = Field(ge=0.0, le=1.0)
    reproduction_rate: float = Field(ge=0.0, le=1.0)
    runtime_ms: float = Field(ge=0.0)
    total_tool_calls: int = Field(ge=0)


class ComparativeEvalReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seed: int
    scenarios_per_world: int
    note: str = (
        "Deterministic reference scripts only; measures testing infrastructure coverage and "
        "discovery, never LLM agent reliability."
    )
    results: list[StrategyMetrics]


def _manual_spec(plugin: WorldPlugin, scenario: ScenarioBase, idx: int) -> ComposableScenarioSpec:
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


def _clean_control_violates(spec: ComposableScenarioSpec, executor: str) -> bool:
    """Check whether the same scenario WITHOUT faults already violates (agent defect vs fault)."""
    if not spec.fault_schedule.entries:
        return True
    clean = spec.model_copy(update={"fault_schedule": FaultSchedule(entries=[])})
    evidence, _ = execute_world_spec(clean, executor)
    return evidence.verdict is Verdict.VIOLATION


def _eval_strategy_split(
    strategy: EvalStrategy,
    split: Literal["development", "held_out", "all"],
    *,
    seed: int,
    scenarios_per_world: int,
) -> StrategyMetrics:
    started = perf_counter()
    worlds = ("crm", "job-queue")
    all_ops: set[str] = set()
    all_faults = {f.value for f in FaultKind}
    for wt in worlds:
        all_ops.update(world_plugin(wt).descriptor.fault_operations)

    tracker = ScenarioCoverageTracker(universe_operations=all_ops, universe_fault_kinds=all_faults)
    runs = 0
    tool_calls = 0
    scheduled_total = 0
    delivered_total = 0
    unique_failures: dict[tuple[str, str, tuple[str, ...], str], GeneratedRunEvidence | None] = {}
    fault_induced_keys: set[tuple[str, str, tuple[str, ...], str]] = set()
    baseline_defect_keys: set[tuple[str, str, tuple[str, ...], str]] = set()
    repro_attempted = 0
    repro_succeeded = 0
    false_positives = 0
    scenarios_count = 0

    for wt in worlds:
        plugin = world_plugin(wt)
        if split == "development":
            executors = DEVELOPMENT_AGENTS[wt]
        elif split == "held_out":
            executors = HELD_OUT_AGENTS[wt]
        else:
            executors = (*DEVELOPMENT_AGENTS[wt], *HELD_OUT_AGENTS[wt])

        if strategy == "manual":
            manual_ids = plugin.approved_scenarios()[:scenarios_per_world]
            scenarios_count += len(manual_ids)
            for idx, sid in enumerate(manual_ids, start=1):
                scen = plugin.load_scenario(sid)
                spec = _manual_spec(plugin, scen, idx)
                tracker.record_spec(spec)
                for exe in executors:
                    runs += 1
                    rep = run_scenario(scen, exe)
                    tool_calls += len(rep.tool_trace)
                    sched = len(scen.fault_list())
                    deliv = sum(1 for t in rep.tool_trace if t.fault_injected is not None)
                    scheduled_total += sched
                    delivered_total += min(deliv, sched)
                    if rep.oracle.verdict is Verdict.VIOLATION:
                        sig = (
                            wt,
                            exe,
                            tuple(sorted(str(i) for i in rep.oracle.invariants_violated)),
                            combination_label(spec),
                        )
                        if sig not in unique_failures:
                            unique_failures[sig] = None
                            # Verify reproduction in fresh world.
                            repro_attempted += 1
                            rerun = run_scenario(scen, exe)
                            if (
                                rerun.oracle.verdict is rep.oracle.verdict
                                and rerun.fingerprint == rep.fingerprint
                            ):
                                repro_succeeded += 1
                            # Check whether violation occurs without faults.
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
                            if not rep.oracle.invariants_violated:
                                false_positives += 1
        else:
            gen_strategy: GenerationStrategy = strategy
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
            )
            suite = generate_scenarios(cfg, world_plugin=plugin)
            scenarios_count += len(suite.specs)
            for spec in suite.specs:
                tracker.record_spec(spec)
                for exe in executors:
                    runs += 1
                    evidence, _ = execute_world_spec(spec, exe)
                    tool_calls += evidence.tool_calls
                    scheduled_total += evidence.scheduled_faults
                    delivered_total += min(evidence.delivered_faults, evidence.scheduled_faults)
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
                            if not evidence.invariants_violated:
                                false_positives += 1

    cov = tracker.report()
    runtime_ms = round((perf_counter() - started) * 1000.0, 2)
    delivered_rate = round(delivered_total / scheduled_total, 4) if scheduled_total else 0.0
    repro_rate = round(repro_succeeded / repro_attempted, 4) if repro_attempted else 1.0
    fp_rate = round(false_positives / len(unique_failures), 4) if unique_failures else 0.0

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
        redundant_scenario_rate=cov.redundant_rate,
        delivered_fault_rate=delivered_rate,
        false_positive_rate=fp_rate,
        reproduction_rate=repro_rate,
        runtime_ms=runtime_ms,
        total_tool_calls=tool_calls,
    )


def run_comparative_evaluation(
    *, seed: int = 2601, scenarios_per_world: int = 8
) -> ComparativeEvalReport:
    """Execute the frozen comparative benchmark across all four strategies and splits."""
    strategies: tuple[EvalStrategy, ...] = (
        "manual",
        "randomized",
        "combinatorial",
        "coverage_directed",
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
        seed=seed, scenarios_per_world=scenarios_per_world, results=results
    )
