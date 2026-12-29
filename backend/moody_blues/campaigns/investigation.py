"""Bounded causal follow-up investigation and scenario minimization (Sections 8 & 9).

Uses controlled comparisons (reproduction, clean control, single-fault ablations, timing shifts,
initial-state simplification) to strengthen failure attribution without claiming definitive general
causality, and greedily minimizes reproducible failing scenarios while preserving original
evidence and never altering an Oracle or removing required invariants.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from moody_blues.campaigns.signatures import classify_failure
from moody_blues.contracts.campaigns import (
    CausalAttributionReport,
    ControlledVariantResult,
    FailureSignature,
    MinimizationAttempt,
    MinimizationReport,
)
from moody_blues.contracts.mcp_proxy import WorkflowManifest
from moody_blues.contracts.oracle import Verdict
from moody_blues.contracts.scenario_composition import (
    ComposableScenarioSpec,
    FaultSchedule,
    FaultScheduleEntry,
    ReproductionMetadata,
)
from moody_blues.scenarios.validator import validate_scenario_spec
from moody_blues.world.plugin import WorldPlugin


@dataclass(frozen=True, slots=True)
class ProbeOutcome:
    """Minimal trusted result returned by a campaign runner callback during follow-up probes."""

    verdict: Verdict
    delivered_faults: int
    invariants_or_checks_violated: list[str]
    tool_calls: int


ProbeCallback = Callable[[ComposableScenarioSpec], ProbeOutcome]


def _preserves_violation(outcome: ProbeOutcome, target_invariants: set[str]) -> bool:
    if outcome.verdict is not Verdict.VIOLATION:
        return False
    if not target_invariants:
        return True
    return target_invariants <= set(outcome.invariants_or_checks_violated)


def _with_schedule(
    spec: ComposableScenarioSpec,
    entries: list[FaultScheduleEntry],
    *,
    suffix: str,
) -> ComposableScenarioSpec:
    reordered = [
        entry.model_copy(update={"sequence_order": idx}) for idx, entry in enumerate(entries)
    ]
    return spec.model_copy(
        update={
            "spec_id": f"{spec.spec_id[:46]}-{suffix}"[:63],
            "fault_schedule": FaultSchedule(entries=reordered),
            "reproduction": ReproductionMetadata(
                generator_id=spec.reproduction.generator_id,
                generator_version=spec.reproduction.generator_version,
                seed=spec.parameters.seed,
                parent_spec_sha256=spec.canonical_sha256(),
                provenance_tags={**spec.reproduction.provenance_tags, "variant": suffix},
            ),
        }
    )


def investigate_failure(
    *,
    signature: FailureSignature,
    original_spec: ComposableScenarioSpec,
    original_run_id: str,
    probe: ProbeCallback,
    world_plugin: WorldPlugin | None = None,
    manifest: WorkflowManifest | None = None,
) -> tuple[CausalAttributionReport, int]:
    """Run controlled contrast experiments to strengthen attribution of a verified failure.

    Returns ``(CausalAttributionReport, extra_tool_calls_used)``.
    """
    target_invs = set(signature.invariants_or_checks)
    variants: list[ControlledVariantResult] = []
    tool_calls_used = 0

    # 1. Fresh reproduction of the exact failing scenario.
    repro_out = probe(original_spec)
    tool_calls_used += repro_out.tool_calls
    reproduced = _preserves_violation(repro_out, target_invs)
    variants.append(
        ControlledVariantResult(
            variant_kind="reproduction",
            description="Exact fresh-world/replay reproduction of original scenario",
            spec_sha256=original_spec.canonical_sha256(),
            verdict=repro_out.verdict,
            delivered_faults=repro_out.delivered_faults,
            invariants_or_checks_violated=list(repro_out.invariants_or_checks_violated),
            preserves_failure_signature=reproduced,
        )
    )

    # 2. Clean control (0 faults) to separate baseline agent defect from fault-induced failure.
    clean_violates = False
    if original_spec.fault_schedule.entries:
        clean_spec = _with_schedule(original_spec, [], suffix="clean")
        if validate_scenario_spec(clean_spec, manifest=manifest, world_plugin=world_plugin).valid:
            clean_out = probe(clean_spec)
            tool_calls_used += clean_out.tool_calls
            clean_violates = _preserves_violation(clean_out, target_invs)
            variants.append(
                ControlledVariantResult(
                    variant_kind="clean_control",
                    description="Identical scenario with all injected faults removed",
                    spec_sha256=clean_spec.canonical_sha256(),
                    verdict=clean_out.verdict,
                    delivered_faults=clean_out.delivered_faults,
                    invariants_or_checks_violated=list(clean_out.invariants_or_checks_violated),
                    preserves_failure_signature=clean_violates,
                )
            )
    else:
        clean_violates = reproduced

    # 3. Single-fault ablation when multiple faults were scheduled.
    entries = list(original_spec.fault_schedule.entries)
    minimal_triggering: list[str] = [e.rule_id for e in entries]
    combination_required = False
    if len(entries) > 1 and not clean_violates:
        solo_preserving: list[str] = []
        for idx, entry in enumerate(entries):
            solo = _with_schedule(original_spec, [entry], suffix=f"solo{idx}")
            if not validate_scenario_spec(solo, manifest=manifest, world_plugin=world_plugin).valid:
                continue
            out = probe(solo)
            tool_calls_used += out.tool_calls
            preserves = _preserves_violation(out, target_invs)
            variants.append(
                ControlledVariantResult(
                    variant_kind="remove_fault",
                    description=f"Isolate single fault {entry.rule_id} ({entry.fault_kind})",
                    spec_sha256=solo.canonical_sha256(),
                    verdict=out.verdict,
                    delivered_faults=out.delivered_faults,
                    invariants_or_checks_violated=list(out.invariants_or_checks_violated),
                    preserves_failure_signature=preserves,
                )
            )
            if preserves:
                solo_preserving.append(entry.rule_id)
        if solo_preserving:
            minimal_triggering = [solo_preserving[0]]
            combination_required = False
        elif reproduced:
            combination_required = True

    # 4. Timing shift check (shift first numeric trigger to call 2 if it was 1, else 1).
    if entries and not clean_violates:
        first = entries[0]
        if isinstance(first.trigger_on_call, int):
            shifted_call = 2 if first.trigger_on_call == 1 else 1
            if not (
                first.fault_kind == "stale_read"
                and shifted_call == 1
                and original_spec.environment.kind != "world"
            ):
                shifted_entry = first.model_copy(
                    update={
                        "rule_id": f"{first.rule_id[:52]}-c{shifted_call}",
                        "trigger_on_call": shifted_call,
                    }
                )
                shifted_spec = _with_schedule(
                    original_spec, [shifted_entry, *entries[1:]], suffix="timing"
                )
                if validate_scenario_spec(
                    shifted_spec, manifest=manifest, world_plugin=world_plugin
                ).valid:
                    t_out = probe(shifted_spec)
                    tool_calls_used += t_out.tool_calls
                    variants.append(
                        ControlledVariantResult(
                            variant_kind="shift_timing",
                            description=(
                                f"Shift {first.target_tool} fault trigger to call {shifted_call}"
                            ),
                            spec_sha256=shifted_spec.canonical_sha256(),
                            verdict=t_out.verdict,
                            delivered_faults=t_out.delivered_faults,
                            invariants_or_checks_violated=list(t_out.invariants_or_checks_violated),
                            preserves_failure_signature=_preserves_violation(t_out, target_invs),
                        )
                    )

    classification = classify_failure(
        verdict=Verdict.VIOLATION if reproduced else repro_out.verdict,
        status="completed",
        scheduled_faults=len(entries),
        delivered_faults=repro_out.delivered_faults,
        clean_control_violates=clean_violates,
    )
    report = CausalAttributionReport(
        signature_id=signature.signature_id,
        original_run_id=original_run_id,
        original_spec_sha256=original_spec.canonical_sha256(),
        classification=classification,
        reproduced=reproduced,
        clean_control_violates=clean_violates,
        combination_required=combination_required,
        minimal_triggering_faults=[] if clean_violates else minimal_triggering,
        variants_tested=variants,
    )
    return report, tool_calls_used


def _total_span(spec: ComposableScenarioSpec) -> int:
    return sum(e.span for e in spec.fault_schedule.entries)


def _initial_records(spec: ComposableScenarioSpec) -> int:
    val = spec.parameters.parameter_overrides.get("initial_records_count", 0)
    return val if isinstance(val, int) and not isinstance(val, bool) else 0


def minimize_failure(
    *,
    signature: FailureSignature,
    original_spec: ComposableScenarioSpec,
    original_run_id: str,
    probe: ProbeCallback,
    max_attempts: int = 12,
    world_plugin: WorldPlugin | None = None,
    manifest: WorkflowManifest | None = None,
) -> tuple[MinimizationReport, int]:
    """Greedily reduce a failing scenario without altering the Oracle or required invariants.

    Preserves the original spec and records every minimization attempt and resulting verdict.
    Returns ``(MinimizationReport, extra_tool_calls_used)``.
    """
    target_invs = set(signature.invariants_or_checks)
    current = original_spec
    attempts: list[MinimizationAttempt] = []
    tool_calls_used = 0

    def try_candidate(candidate: ComposableScenarioSpec, reduction_kind: str) -> bool:
        nonlocal current, tool_calls_used
        if len(attempts) >= max_attempts:
            return False
        if not validate_scenario_spec(
            candidate, manifest=manifest, world_plugin=world_plugin
        ).valid:
            return False
        out = probe(candidate)
        tool_calls_used += out.tool_calls
        preserved = _preserves_violation(out, target_invs)
        attempts.append(
            MinimizationAttempt(
                attempt_index=len(attempts) + 1,
                reduction_kind=reduction_kind,
                spec_sha256=candidate.canonical_sha256(),
                fault_count=len(candidate.fault_schedule.entries),
                total_span=_total_span(candidate),
                initial_records=_initial_records(candidate),
                verdict=out.verdict,
                preserved_failure=preserved,
                accepted=preserved,
            )
        )
        if preserved:
            current = candidate
            return True
        return False

    # Pass 1: try removing all faults (check if baseline defect needs 0 faults).
    if current.fault_schedule.entries:
        try_candidate(_with_schedule(current, [], suffix="min0"), "remove_all_faults")

    # Pass 2: greedily remove individual faults while preserving the verified failure.
    changed = True
    while changed and len(current.fault_schedule.entries) > 1 and len(attempts) < max_attempts:
        changed = False
        entries = list(current.fault_schedule.entries)
        for idx in range(len(entries)):
            reduced = [*entries[:idx], *entries[idx + 1 :]]
            cand = _with_schedule(current, reduced, suffix=f"drop{len(attempts)}")
            if try_candidate(cand, f"drop_fault:{entries[idx].rule_id}"):
                changed = True
                break

    # Pass 3: shrink span > 1 down to 1 and strip optional trigger_condition where unnecessary.
    for idx, entry in enumerate(list(current.fault_schedule.entries)):
        if len(attempts) >= max_attempts:
            break
        if entry.span > 1:
            entries = list(current.fault_schedule.entries)
            entries[idx] = entry.model_copy(update={"span": 1})
            try_candidate(
                _with_schedule(current, entries, suffix=f"sp{len(attempts)}"),
                f"reduce_span:{entry.rule_id}",
            )
        if entry.trigger_condition is not None and len(attempts) < max_attempts:
            entries = list(current.fault_schedule.entries)
            entries[idx] = entry.model_copy(update={"trigger_condition": None})
            try_candidate(
                _with_schedule(current, entries, suffix=f"nc{len(attempts)}"),
                f"drop_trigger_condition:{entry.rule_id}",
            )

    # Pass 4: reduce initial_records_count to 0 if present and > 0.
    if _initial_records(current) > 0 and len(attempts) < max_attempts:
        overrides = dict(current.parameters.parameter_overrides)
        overrides["initial_records_count"] = 0
        overrides.pop("preexisting_same_email", None)
        overrides.pop("preexisting_identical_customer", None)
        overrides.pop("preexisting_duplicate_job", None)
        if "preexisting_reserved_qty" in overrides:
            overrides["preexisting_reserved_qty"] = 0
        cand = current.model_copy(
            update={
                "spec_id": f"{current.spec_id[:50]}-minst"[:63],
                "parameters": current.parameters.model_copy(
                    update={"initial_state_ref": "minimized", "parameter_overrides": overrides}
                ),
            }
        )
        try_candidate(cand, "simplify_initial_state")

    reduced_flag = current.canonical_sha256() != original_spec.canonical_sha256() and (
        len(current.fault_schedule.entries) < len(original_spec.fault_schedule.entries)
        or _total_span(current) < _total_span(original_spec)
        or _initial_records(current) < _initial_records(original_spec)
    )
    report = MinimizationReport(
        signature_id=signature.signature_id,
        original_run_id=original_run_id,
        original_spec_sha256=original_spec.canonical_sha256(),
        original_fault_count=len(original_spec.fault_schedule.entries),
        minimized_spec_sha256=current.canonical_sha256(),
        minimized_fault_count=len(current.fault_schedule.entries),
        reduction_achieved=reduced_flag,
        attempts=attempts,
        minimized_spec=current,
    )
    return report, tool_calls_used
