"""Transparent coverage tracking for procedural and coverage-directed scenario generation.

Separates planned coverage, executed coverage, delivered fault coverage, verified outcome coverage,
and undelivered scenarios so undelivered scheduled faults never inflate coverage numbers.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence

from pydantic import BaseModel, ConfigDict, Field

from moody_blues.contracts.scenario_composition import ComposableScenarioSpec, FaultScheduleEntry


def _entry_signature(entry: FaultScheduleEntry) -> dict[str, object]:
    return {
        "fault_kind": entry.fault_kind,
        "target_tool": entry.target_tool,
        "trigger_on_call": entry.trigger_on_call,
        "span": entry.span,
        "latency_ms": entry.latency_ms,
        "error_code": entry.error_code,
        "trigger_condition": (
            entry.trigger_condition.model_dump(mode="json")
            if entry.trigger_condition is not None
            else None
        ),
    }


def semantic_key(spec: ComposableScenarioSpec) -> str:
    """Hash of a scenario's effective test conditions, ignoring cosmetic IDs and sequence index."""
    faults = sorted(
        (_entry_signature(e) for e in spec.fault_schedule.entries),
        key=lambda d: json.dumps(d, sort_keys=True),
    )
    payload = {
        "env_kind": spec.environment.kind,
        "world_type": spec.environment.world_type,
        "initial_state_ref": spec.parameters.initial_state_ref,
        "parameter_overrides": spec.parameters.parameter_overrides,
        "faults": faults,
        "invariants": sorted(spec.verification.invariants),
        "protocol_checks": sorted(spec.verification.protocol_checks),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def trigger_label(entry: FaultScheduleEntry) -> str:
    cond = ""
    if entry.trigger_condition is not None:
        parts = [
            f"{k}={v}"
            for k, v in sorted(entry.trigger_condition.model_dump(exclude_none=True).items())
        ]
        cond = f"|cond:{','.join(parts)}"
    err = f"|err:{entry.error_code}" if entry.error_code else ""
    lat = f"|lat:{entry.latency_ms}" if entry.latency_ms else ""
    base = f"{entry.target_tool}:{entry.fault_kind}@call={entry.trigger_on_call}:span={entry.span}"
    return f"{base}{err}{lat}{cond}"


def combination_label(spec: ComposableScenarioSpec) -> str:
    if not spec.fault_schedule.entries:
        return "clean_control"
    parts = sorted(f"{e.target_tool}:{e.fault_kind}" for e in spec.fault_schedule.entries)
    return "+".join(parts)


class CoverageReport(BaseModel):
    """Transparent summary separating planned, executed, delivered, and verified coverage."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    total_scenarios: int = Field(ge=0)
    unique_scenarios: int = Field(ge=0)
    duplicate_scenarios: int = Field(ge=0)
    redundant_rate: float = Field(ge=0.0, le=1.0)
    operations_exercised: list[str]
    operations_universe: list[str]
    operation_coverage: float = Field(ge=0.0, le=1.0)
    fault_kinds_exercised: list[str]
    fault_kinds_universe: list[str]
    fault_coverage: float = Field(ge=0.0, le=1.0)
    trigger_conditions_exercised: list[str]
    fault_combinations_exercised: list[str]
    verification_rules_exercised: list[str]
    scheduled_faults_total: int = Field(ge=0)
    delivered_faults_total: int = Field(ge=0)
    undelivered_faults_total: int = Field(ge=0)
    delivered_fault_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    # Sprint 27 execution-grounded metrics (distinct from planned coverage above).
    executed_operations: list[str] = Field(default_factory=list[str])
    executed_operation_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    delivered_fault_kinds: list[str] = Field(default_factory=list[str])
    delivered_fault_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    verified_outcome_rules: list[str] = Field(default_factory=list[str])
    verified_outcome_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    undelivered_scenarios: int = Field(default=0, ge=0)
    undelivered_scenario_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    unexplored_combinations: list[str] = Field(default_factory=list[str])


class ScenarioCoverageTracker:
    """Mutable accumulator for coverage-directed selection and execution-grounded accounting."""

    def __init__(
        self,
        *,
        universe_operations: Iterable[str],
        universe_fault_kinds: Iterable[str],
        universe_verification_rules: Iterable[str] = (),
        candidate_combinations: Iterable[str] = (),
    ) -> None:
        self._universe_ops = sorted(set(universe_operations))
        self._universe_faults = sorted(set(universe_fault_kinds))
        self._universe_rules = sorted(set(universe_verification_rules))
        self._candidate_combos = sorted(set(candidate_combinations))
        self._total = 0
        self._semantic_keys: set[str] = set()
        self._ops: set[str] = set()
        self._faults: set[str] = set()
        self._triggers: set[str] = set()
        self._combos: set[str] = set()
        self._state_variants: set[str] = set()
        self._verification_rules: set[str] = set()
        self._scheduled_faults = 0
        self._executed_scheduled_faults = 0
        self._delivered_faults = 0
        self._delivery_recorded = False
        self._executed_ops: set[str] = set()
        self._delivered_fault_kinds: set[str] = set()
        self._verified_rules: set[str] = set()
        self._faulted_runs = 0
        self._undelivered_runs = 0

    def register_universe_combinations(self, specs: Sequence[ComposableScenarioSpec]) -> None:
        combos = set(self._candidate_combos) | {combination_label(s) for s in specs}
        self._candidate_combos = sorted(combos)

    def marginal_gain(
        self, spec: ComposableScenarioSpec, *, required_objectives: Iterable[str] = ()
    ) -> tuple[float, bool]:
        """Score how much uncovered territory ``spec`` adds. Returns ``(score, is_duplicate)``."""
        key = semantic_key(spec)
        if key in self._semantic_keys:
            return 0.0, True
        score = 0.0
        required = set(required_objectives)
        for entry in spec.fault_schedule.entries:
            if entry.target_tool not in self._ops:
                score += 6.0 if entry.target_tool in required else 4.0
            if entry.fault_kind not in self._faults:
                score += 8.0 if entry.fault_kind in required else 5.0
            tlabel = trigger_label(entry)
            if tlabel not in self._triggers:
                score += 2.0
            # Mild preference for call-1 triggers over call-2+ when coverage is otherwise tied.
            if entry.trigger_on_call == 1:
                score += 0.5
        combo = combination_label(spec)
        if combo not in self._combos:
            score += 7.0 if combo in required else 3.5
        state_ref = spec.parameters.initial_state_ref or "default"
        if state_ref not in self._state_variants:
            score += 2.5
        for rule in (*spec.verification.invariants, *spec.verification.protocol_checks):
            if rule not in self._verification_rules:
                score += 1.5
        return score, False

    def record_spec(self, spec: ComposableScenarioSpec) -> bool:
        """Record a planned scenario. Returns ``True`` if semantically unique."""
        self._total += 1
        key = semantic_key(spec)
        is_unique = key not in self._semantic_keys
        self._semantic_keys.add(key)
        for entry in spec.fault_schedule.entries:
            self._ops.add(entry.target_tool)
            self._faults.add(entry.fault_kind)
            self._triggers.add(trigger_label(entry))
            self._scheduled_faults += 1
        self._combos.add(combination_label(spec))
        self._state_variants.add(spec.parameters.initial_state_ref or "default")
        for rule in (*spec.verification.invariants, *spec.verification.protocol_checks):
            self._verification_rules.add(rule)
        return is_unique

    def record_execution(
        self,
        *,
        scheduled_faults: int,
        delivered_faults: int,
        executed_operations: Iterable[str] = (),
        delivered_fault_kinds: Iterable[str] = (),
        verified_rules: Iterable[str] = (),
    ) -> None:
        """Record execution-grounded delivery and verification metrics for one run."""
        self._delivery_recorded = True
        self._executed_scheduled_faults += max(scheduled_faults, 0)
        self._delivered_faults += min(delivered_faults, max(scheduled_faults, 0))
        self._executed_ops.update(executed_operations)
        self._delivered_fault_kinds.update(delivered_fault_kinds)
        if scheduled_faults > 0:
            self._faulted_runs += 1
            if delivered_faults == 0:
                self._undelivered_runs += 1
            else:
                self._verified_rules.update(verified_rules)
        else:
            self._verified_rules.update(verified_rules)

    def report(self) -> CoverageReport:
        unique = len(self._semantic_keys)
        dups = self._total - unique
        redundant_rate = dups / self._total if self._total else 0.0
        op_cov = (
            len(self._ops & set(self._universe_ops)) / len(self._universe_ops)
            if self._universe_ops
            else 0.0
        )
        fault_cov = (
            len(self._faults & set(self._universe_faults)) / len(self._universe_faults)
            if self._universe_faults
            else 0.0
        )
        denom = (
            self._executed_scheduled_faults if self._delivery_recorded else self._scheduled_faults
        )
        undelivered = max(denom - self._delivered_faults, 0)
        delivered_rate: float | None = None
        exec_op_cov: float | None = None
        deliv_fault_cov: float | None = None
        ver_cov: float | None = None
        undeliv_scen_rate: float | None = None
        if self._delivery_recorded:
            if denom > 0:
                delivered_rate = self._delivered_faults / denom
            if self._universe_ops:
                exec_op_cov = len(self._executed_ops & set(self._universe_ops)) / len(
                    self._universe_ops
                )
            if self._universe_faults:
                deliv_fault_cov = len(
                    self._delivered_fault_kinds & set(self._universe_faults)
                ) / len(self._universe_faults)
            rule_universe = set(self._universe_rules) | self._verification_rules
            if rule_universe:
                ver_cov = len(self._verified_rules & rule_universe) / len(rule_universe)
            if self._faulted_runs > 0:
                undeliv_scen_rate = self._undelivered_runs / self._faulted_runs

        unexplored = [c for c in self._candidate_combos if c not in self._combos]
        return CoverageReport(
            total_scenarios=self._total,
            unique_scenarios=unique,
            duplicate_scenarios=dups,
            redundant_rate=round(redundant_rate, 4),
            operations_exercised=sorted(self._ops),
            operations_universe=list(self._universe_ops),
            operation_coverage=round(op_cov, 4),
            fault_kinds_exercised=sorted(self._faults),
            fault_kinds_universe=list(self._universe_faults),
            fault_coverage=round(fault_cov, 4),
            trigger_conditions_exercised=sorted(self._triggers),
            fault_combinations_exercised=sorted(self._combos),
            verification_rules_exercised=sorted(self._verification_rules),
            scheduled_faults_total=self._scheduled_faults,
            delivered_faults_total=self._delivered_faults,
            undelivered_faults_total=undelivered,
            delivered_fault_rate=None if delivered_rate is None else round(delivered_rate, 4),
            executed_operations=sorted(self._executed_ops),
            executed_operation_coverage=None if exec_op_cov is None else round(exec_op_cov, 4),
            delivered_fault_kinds=sorted(self._delivered_fault_kinds),
            delivered_fault_coverage=(
                None if deliv_fault_cov is None else round(deliv_fault_cov, 4)
            ),
            verified_outcome_rules=sorted(self._verified_rules),
            verified_outcome_coverage=None if ver_cov is None else round(ver_cov, 4),
            undelivered_scenarios=self._undelivered_runs,
            undelivered_scenario_rate=(
                None if undeliv_scen_rate is None else round(undeliv_scen_rate, 4)
            ),
            unexplored_combinations=unexplored,
        )
