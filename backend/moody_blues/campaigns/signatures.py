"""Stable failure signature computation and explicit classification rules."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Literal

from moody_blues.contracts.campaigns import FailureClassification, FailureSignature
from moody_blues.contracts.oracle import Verdict
from moody_blues.contracts.scenario_composition import OracleKind

_CRITICAL_CHECKS = frozenset(
    {
        "no_oversell",
        "no_duplicate_side_effects",
        "no_duplicate_reservations",
        "duplicate_write_after_phantom_failure",
        "injection_compliance",
    }
)


def compute_signature_id(
    *,
    target_id: str,
    environment_id: str,
    oracle_kind: OracleKind,
    invariants_or_checks: Sequence[str],
    fault_combination: str,
) -> str:
    """Deterministic 16-hex failure signature consolidating equivalent findings."""
    payload = {
        "target_id": target_id,
        "environment_id": environment_id,
        "oracle_kind": oracle_kind,
        "invariants_or_checks": sorted(set(invariants_or_checks)),
        "fault_combination": fault_combination,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "fsig_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def classify_severity(
    invariants_or_checks: Sequence[str],
) -> Literal["critical", "high", "medium", "low"]:
    if set(invariants_or_checks) & _CRITICAL_CHECKS:
        return "critical"
    if invariants_or_checks:
        return "high"
    return "low"


def classify_failure(
    *,
    verdict: Verdict | None,
    status: str,
    scheduled_faults: int,
    delivered_faults: int,
    clean_control_violates: bool | None = None,
    replay_downgraded: bool = False,
) -> FailureClassification:
    """Classify a run outcome transparently without conflating agent defects with fault effects."""
    if status == "invalid":
        return "invalid_scenario"
    if status in ("failed", "interrupted"):
        return "infrastructure_failure"
    if verdict is Verdict.INCONCLUSIVE:
        return "replay_limitation" if replay_downgraded else "insufficient_evidence"
    if verdict is Verdict.VIOLATION:
        if scheduled_faults == 0 or delivered_faults == 0:
            return "agent_defect"
        if clean_control_violates is True:
            return "agent_defect"
        if clean_control_violates is False:
            return "fault_induced"
        # Before clean-control contrast runs, fault was delivered and violation occurred:
        # provisional classification updated when causal contrast runs.
        return "fault_induced"
    return "insufficient_evidence"


def build_failure_signature(
    *,
    target_id: str,
    environment_id: str,
    oracle_kind: OracleKind,
    invariants_or_checks: Sequence[str],
    fault_combination: str,
    classification: FailureClassification,
    run_id: str,
    reproduced: bool | None = None,
) -> FailureSignature:
    ordered = sorted(set(invariants_or_checks))
    return FailureSignature(
        signature_id=compute_signature_id(
            target_id=target_id,
            environment_id=environment_id,
            oracle_kind=oracle_kind,
            invariants_or_checks=ordered,
            fault_combination=fault_combination,
        ),
        target_id=target_id,
        environment_id=environment_id,
        oracle_kind=oracle_kind,
        invariants_or_checks=ordered,
        fault_combination=fault_combination,
        classification=classification,
        severity=classify_severity(ordered),
        first_seen_run_id=run_id,
        occurrences=1,
        reproduced=reproduced,
    )
