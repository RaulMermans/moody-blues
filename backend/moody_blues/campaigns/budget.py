"""Thread-safe campaign budget ledger with atomic pre-reservation and guarantee classification.

Solves Sprint 28 budget-overspend defects:
- Reserves execution slots and worst-case/sliced tool-call allowances BEFORE scheduling work.
- Prevents parallel workers from collectively overspending the same remaining budget by assigning
  each concurrent worker an exclusive tool-call slice clamped to its execution boundary.
- Tracks primary executions, reproductions, investigation probes, minimizations, tool calls,
  wall-clock time, model calls, and advisory estimated inference cost in one ledger.
- Never discards an execution that already occurred; settles actual consumption cleanly.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from time import perf_counter
from typing import Literal

from moody_blues.contracts.campaigns import (
    BudgetAccountingSnapshot,
    BudgetEnforcementLevel,
    CampaignBudget,
    CampaignTargetKind,
)

ExecutionKind = Literal["primary", "reproduction", "attribution", "minimization"]


@dataclass(frozen=True, slots=True)
class BudgetReservation:
    """An active reservation held by one in-flight execution until settled or released."""

    reservation_id: int
    kind: ExecutionKind
    tool_call_allowance: int
    wall_seconds_allowance: float


def budget_enforcement_levels(target_kind: CampaignTargetKind) -> dict[str, BudgetEnforcementLevel]:
    """Explicitly classify which budget limits are hard-enforced vs advisory per target kind."""
    tool_level: BudgetEnforcementLevel = (
        "enforced_hard"
        if target_kind in ("world_reference", "world_external_agent")
        else "post_call_accounted"
    )
    return {
        "max_scenarios": "enforced_hard",
        "max_executions": "enforced_hard",
        "max_tool_calls": tool_level,
        "max_wall_seconds": "enforced_hard",
        "max_model_calls": "enforced_hard",
        "max_reproduction_attempts": "enforced_hard",
        "max_investigation_probes": "enforced_hard",
        "max_minimization_attempts": "enforced_hard",
        "max_inference_cost_usd": "advisory_estimate",
    }


class CampaignBudgetLedger:
    """Thread-safe budget enforcer shared across sequential, parallel, and follow-up executions."""

    def __init__(
        self,
        budget: CampaignBudget,
        *,
        target_kind: CampaignTargetKind,
        initial_primary_executions: int = 0,
        initial_reproduction_executions: int = 0,
        initial_investigation_probes: int = 0,
        initial_minimization_executions: int = 0,
        initial_primary_tool_calls: int = 0,
        initial_followup_tool_calls: int = 0,
        initial_model_calls: int = 0,
        initial_estimated_cost_usd: float = 0.0,
        initial_elapsed_seconds: float = 0.0,
    ) -> None:
        self._budget = budget
        self._target_kind: CampaignTargetKind = target_kind
        self._lock = threading.Lock()
        self._next_res_id = 1
        self._started_mono = perf_counter()
        self._base_elapsed = initial_elapsed_seconds

        self._primary_execs = initial_primary_executions
        self._repro_execs = initial_reproduction_executions
        self._invest_probes = initial_investigation_probes
        self._min_execs = initial_minimization_executions
        self._primary_tool_calls = initial_primary_tool_calls
        self._followup_tool_calls = initial_followup_tool_calls
        self._model_calls = initial_model_calls
        self._estimated_cost_usd = initial_estimated_cost_usd

        # Active reservations: reservation_id -> (kind, reserved_tool_calls)
        self._active: dict[int, tuple[ExecutionKind, int]] = {}

    def elapsed_seconds(self) -> float:
        return round(self._base_elapsed + (perf_counter() - self._started_mono), 3)

    def remaining_wall_seconds(self) -> float:
        return max(0.0, round(self._budget.max_wall_seconds - self.elapsed_seconds(), 3))

    def _used_executions_unlocked(self) -> int:
        return (
            self._primary_execs
            + self._repro_execs
            + self._invest_probes
            + self._min_execs
            + len(self._active)
        )

    def _used_and_reserved_tool_calls_unlocked(self) -> int:
        reserved = sum(tc for _, tc in self._active.values())
        return self._primary_tool_calls + self._followup_tool_calls + reserved

    def remaining_tool_calls(self) -> int:
        with self._lock:
            return max(
                0, self._budget.max_tool_calls - self._used_and_reserved_tool_calls_unlocked()
            )

    def exhaustion_reason(self, kind: ExecutionKind = "primary") -> str | None:
        with self._lock:
            return self._exhaustion_reason_unlocked(kind)

    def _exhaustion_reason_unlocked(self, kind: ExecutionKind) -> str | None:
        if self.elapsed_seconds() >= self._budget.max_wall_seconds:
            return "max_wall_seconds_reached"
        if self._budget.max_executions is not None and (
            self._used_executions_unlocked() >= self._budget.max_executions
        ):
            return "max_executions_reached"
        if kind == "primary":
            active_primary = sum(1 for k, _ in self._active.values() if k == "primary")
            if self._primary_execs + active_primary >= self._budget.max_scenarios:
                return "max_scenarios_reached"
        elif kind == "reproduction":
            active_r = sum(1 for k, _ in self._active.values() if k == "reproduction")
            if self._repro_execs + active_r >= self._budget.max_reproduction_attempts:
                return "max_reproduction_attempts_reached"
        elif kind == "attribution":
            active_a = sum(1 for k, _ in self._active.values() if k == "attribution")
            if self._invest_probes + active_a >= self._budget.max_investigation_probes:
                return "max_investigation_probes_reached"
        elif kind == "minimization":
            active_m = sum(1 for k, _ in self._active.values() if k == "minimization")
            if self._min_execs + active_m >= self._budget.max_minimization_attempts:
                return "max_minimization_attempts_reached"
        if self._used_and_reserved_tool_calls_unlocked() >= self._budget.max_tool_calls:
            return "max_tool_calls_reached"
        if (
            self._budget.max_inference_cost_usd is not None
            and self._estimated_cost_usd >= self._budget.max_inference_cost_usd
        ):
            return "max_inference_cost_usd_reached"
        return None

    def reserve_execution(
        self,
        kind: ExecutionKind,
        *,
        requested_tool_calls: int,
        requested_wall_seconds: float,
    ) -> tuple[BudgetReservation | None, str | None]:
        """Atomically reserve one execution slot and an exclusive tool-call allowance.

        Returns ``(reservation, None)`` on success or ``(None, exhaustion_reason)`` when refused.
        """
        with self._lock:
            reason = self._exhaustion_reason_unlocked(kind)
            if reason is not None:
                return None, reason
            rem_tc = self._budget.max_tool_calls - self._used_and_reserved_tool_calls_unlocked()
            if rem_tc < 1:
                return None, "max_tool_calls_reached"
            rem_wall = self.remaining_wall_seconds()
            if rem_wall <= 0.0:
                return None, "max_wall_seconds_reached"

            allowance = min(max(1, requested_tool_calls), rem_tc)
            wall_allow = min(max(0.1, requested_wall_seconds), rem_wall)
            res_id = self._next_res_id
            self._next_res_id += 1
            self._active[res_id] = (kind, allowance)
            return (
                BudgetReservation(
                    reservation_id=res_id,
                    kind=kind,
                    tool_call_allowance=allowance,
                    wall_seconds_allowance=wall_allow,
                ),
                None,
            )

    def reserve_parallel_batch(
        self,
        requested_count: int,
        *,
        per_spec_requested_tool_calls: list[int],
        per_spec_requested_wall: list[float],
    ) -> list[BudgetReservation]:
        """Reserve exclusive non-overlapping tool-call slices for up to ``concurrency_limit`` tasks.

        Because ``sum(slice_i) <= remaining_tool_calls``, concurrent workers can never collectively
        overspend ``max_tool_calls`` on hard-enforced targets.
        """
        with self._lock:
            rem_wall = self.remaining_wall_seconds()
            if rem_wall <= 0.0 or requested_count <= 0:
                return []
            rem_tc = self._budget.max_tool_calls - self._used_and_reserved_tool_calls_unlocked()
            if rem_tc < 1:
                return []

            active_primary = sum(1 for k, _ in self._active.values() if k == "primary")
            rem_primary = max(
                0, self._budget.max_scenarios - (self._primary_execs + active_primary)
            )
            rem_exec = (
                max(0, self._budget.max_executions - self._used_executions_unlocked())
                if self._budget.max_executions is not None
                else rem_primary
            )
            max_slots = min(
                requested_count,
                self._budget.concurrency_limit,
                rem_primary,
                rem_exec,
                rem_tc,
            )
            if max_slots <= 0:
                return []

            # Distribute remaining tool calls evenly across concurrent workers (bounded by each
            # spec's requested ceiling) so every worker holds an exclusive non-overlapping slice.
            base_slice = max(1, rem_tc // max_slots)
            reservations: list[BudgetReservation] = []
            pool_left = rem_tc
            for idx in range(max_slots):
                if pool_left < 1:
                    break
                want = max(1, per_spec_requested_tool_calls[idx])
                allowance = min(want, base_slice if idx < max_slots - 1 else pool_left, pool_left)
                pool_left -= allowance
                res_id = self._next_res_id
                self._next_res_id += 1
                self._active[res_id] = ("primary", allowance)
                reservations.append(
                    BudgetReservation(
                        reservation_id=res_id,
                        kind="primary",
                        tool_call_allowance=allowance,
                        wall_seconds_allowance=min(
                            max(0.1, per_spec_requested_wall[idx]), rem_wall
                        ),
                    )
                )
            return reservations

    def settle(
        self,
        reservation: BudgetReservation,
        *,
        actual_tool_calls: int,
        executed: bool = True,
    ) -> None:
        """Finalize an active reservation with actual observed tool calls (never drops work)."""
        with self._lock:
            self._active.pop(reservation.reservation_id, None)
            if not executed:
                return
            tc = max(0, actual_tool_calls)
            if reservation.kind == "primary":
                self._primary_execs += 1
                self._primary_tool_calls += tc
            elif reservation.kind == "reproduction":
                self._repro_execs += 1
                self._followup_tool_calls += tc
            elif reservation.kind == "attribution":
                self._invest_probes += 1
                self._followup_tool_calls += tc
            elif reservation.kind == "minimization":
                self._min_execs += 1
                self._followup_tool_calls += tc

    def reserve_model_call(self, *, estimated_cost_usd: float = 0.0) -> bool:
        with self._lock:
            if self._model_calls >= self._budget.max_model_calls:
                return False
            if (
                self._budget.max_inference_cost_usd is not None
                and self._estimated_cost_usd + estimated_cost_usd
                > self._budget.max_inference_cost_usd
            ):
                return False
            self._model_calls += 1
            self._estimated_cost_usd = round(
                self._estimated_cost_usd + max(0.0, estimated_cost_usd), 6
            )
            return True

    def snapshot(self) -> BudgetAccountingSnapshot:
        with self._lock:
            total_execs = (
                self._primary_execs + self._repro_execs + self._invest_probes + self._min_execs
            )
            return BudgetAccountingSnapshot(
                primary_executions=self._primary_execs,
                reproduction_executions=self._repro_execs,
                investigation_probes=self._invest_probes,
                minimization_executions=self._min_execs,
                total_executions=total_execs,
                primary_tool_calls=self._primary_tool_calls,
                followup_tool_calls=self._followup_tool_calls,
                total_tool_calls=self._primary_tool_calls + self._followup_tool_calls,
                model_calls_used=self._model_calls,
                estimated_inference_cost_usd=self._estimated_cost_usd,
                elapsed_seconds=self.elapsed_seconds(),
                enforcement_levels=budget_enforcement_levels(self._target_kind),
            )
