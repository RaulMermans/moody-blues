"""Transactional campaign persistence, exclusive resume locking, and crash recovery (Section 4).

Guarantees (under POSIX ``fsync`` + atomic rename; physical power-loss durability is NOT claimed
unless validated on target storage hardware):
1. Exclusive non-blocking ``fcntl.flock`` lock on ``.campaign.lock`` prevents concurrent resume
   or duplicate execution races on the same campaign directory.
2. Append-only hash-chained ``journal.jsonl`` records every lifecycle phase with ``fsync``:
   ``intent_recorded`` -> ``evidence_committed`` -> ``checkpoint_committed`` -> ``inflight_cleared``
3. Per-run ``inflight/<run_id>.json`` markers are removed ONLY AFTER both ``runs/<run_id>.json``
   and ``state.json`` have been durably committed via ``fsync`` + ``os.replace``.
4. Recovery (``recover_campaign_store``) reconciles all crash windows:
   - Orphaned valid evidence written before checkpointing is replayed into ``state.runs`` so
     completed work never disappears after restart.
   - Unfinished in-flight intents are marked ``interrupted`` without automatically repeating
     uncertain side effects.
   - Corrupt/partial temp or evidence files are moved to ``quarantine/`` and recorded.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import ValidationError

from moody_blues.contracts.campaigns import (
    CampaignRunRecord,
    CampaignState,
    ExecutionIntentRecord,
    RecoveryEventRecord,
)
from moody_blues.contracts.scenario_composition import ComposableScenarioSpec
from moody_blues.scenarios.coverage import combination_label
from moody_blues.scenarios.mcp_runner import GeneratedMcpRunEvidence
from moody_blues.scenarios.world_adapter import GeneratedRunEvidence

JournalPhase = Literal[
    "intent_recorded",
    "evidence_committed",
    "checkpoint_committed",
    "inflight_cleared",
    "recovery_applied",
]

CrashHook = Callable[[str], None]


class CampaignLockError(RuntimeError):
    """Raised when another process already holds the exclusive campaign execution lock."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def durable_write_json(
    path: Path,
    payload: dict[str, Any],
    *,
    mid_write_hook: Callable[[], None] | None = None,
) -> None:
    """Atomically write JSON with fsync on file and parent directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    data = (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode("utf-8")
    with open(tmp, "wb") as fh:
        if mid_write_hook is not None:
            # Write partial prefix, flush to disk, then invoke hook to test mid-write crashes.
            fh.write(data[: max(1, len(data) // 3)])
            fh.flush()
            mid_write_hook()
            fh.write(data[max(1, len(data) // 3) :])
        else:
            fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


@contextmanager
def acquire_campaign_lock(campaign_dir: Path) -> Generator[None]:
    """Acquire an exclusive non-blocking process lock preventing concurrent campaign resume."""
    campaign_dir.mkdir(parents=True, exist_ok=True)
    lock_path = campaign_dir / ".campaign.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CampaignLockError(
                f"campaign directory {campaign_dir} is already locked by an active runner"
            ) from exc
        os.ftruncate(fd, 0)
        os.write(fd, f"pid={os.getpid()}\n".encode())
        os.fsync(fd)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


class TransactionalCampaignStore:
    """Durable journal + inflight + evidence + checkpoint store for one campaign directory."""

    def __init__(self, campaign_dir: Path, *, crash_hook: CrashHook | None = None) -> None:
        self.campaign_dir = campaign_dir
        self.runs_dir = campaign_dir / "runs"
        self.inflight_dir = campaign_dir / "inflight"
        self.quarantine_dir = campaign_dir / "quarantine"
        self.state_path = campaign_dir / "state.json"
        self.journal_path = campaign_dir / "journal.jsonl"
        self._crash_hook = crash_hook
        self._seq = 0
        self._prev_hash = "0" * 64
        self._init_journal_cursor()

    def _init_journal_cursor(self) -> None:
        if not self.journal_path.is_file():
            return
        for raw_line in self.journal_path.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                break
            if isinstance(entry, dict) and "seq" in entry and "entry_sha256" in entry:
                typed_entry = cast("dict[str, Any]", entry)
                self._seq = int(typed_entry["seq"])
                self._prev_hash = str(typed_entry["entry_sha256"])

    def _maybe_crash(self, point: str) -> None:
        if self._crash_hook is not None:
            self._crash_hook(point)

    def ensure_dirs(self) -> None:
        self.campaign_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.inflight_dir.mkdir(parents=True, exist_ok=True)

    def append_journal(self, phase: JournalPhase, payload: dict[str, Any]) -> dict[str, Any]:
        """Append one hash-chained, fsync'd journal record."""
        self.ensure_dirs()
        self._seq += 1
        body = {
            "seq": self._seq,
            "timestamp_utc": _utc_now().isoformat(),
            "phase": phase,
            "prev_sha256": self._prev_hash,
            "payload": payload,
        }
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        entry_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        record = {**body, "entry_sha256": entry_sha}
        line = (
            json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
        ).encode("utf-8")
        with open(self.journal_path, "ab") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        self._prev_hash = entry_sha
        return record

    def read_journal(self) -> list[dict[str, Any]]:
        if not self.journal_path.is_file():
            return []
        entries: list[dict[str, Any]] = []
        for raw_line in self.journal_path.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                break
            if isinstance(parsed, dict):
                entries.append(cast("dict[str, Any]", parsed))
        return entries

    def inflight_path_for(self, run_id: str) -> Path:
        return self.inflight_dir / f"{run_id}.json"

    def record_intent(
        self,
        *,
        intent: ExecutionIntentRecord,
        run_index: int,
        spec: ComposableScenarioSpec,
    ) -> Path:
        """Persist execution intent and inflight marker BEFORE starting execution."""
        self.ensure_dirs()
        self._maybe_crash("before_intent")
        marker = self.inflight_path_for(intent.run_id)
        durable_write_json(
            marker,
            {
                "intent": intent.model_dump(mode="json"),
                "run_index": run_index,
                "run_id": intent.run_id,
                "spec": spec.model_dump(mode="json"),
            },
        )
        self.append_journal(
            "intent_recorded",
            {
                "intent_id": intent.intent_id,
                "run_id": intent.run_id,
                "kind": intent.kind,
                "spec_sha256": intent.spec_sha256,
                "reserved_tool_calls": intent.reserved_tool_calls,
            },
        )
        self._maybe_crash("after_intent_before_execution")
        return marker

    def commit_evidence(self, run_id: str, evidence_payload: dict[str, Any]) -> Path:
        """Persist run evidence atomically BEFORE updating campaign checkpoint."""
        self.ensure_dirs()
        self._maybe_crash("before_evidence_persist")
        ev_file = self.runs_dir / f"{run_id}.json"
        durable_write_json(
            ev_file,
            evidence_payload,
            mid_write_hook=(
                (lambda: self._maybe_crash("during_evidence_persist"))
                if self._crash_hook is not None
                else None
            ),
        )
        ev_sha = hashlib.sha256(ev_file.read_bytes()).hexdigest()
        self.append_journal(
            "evidence_committed",
            {
                "run_id": run_id,
                "evidence_file": str(ev_file.relative_to(self.campaign_dir)),
                "evidence_sha256": ev_sha,
            },
        )
        self._maybe_crash("after_evidence_before_checkpoint")
        return ev_file

    def commit_checkpoint(self, state: CampaignState) -> Path:
        """Atomically persist campaign state BEFORE clearing any inflight markers."""
        self.ensure_dirs()
        durable_write_json(self.state_path, state.model_dump(mode="json"))
        self.append_journal(
            "checkpoint_committed",
            {
                "campaign_id": state.campaign_id,
                "status": state.status,
                "runs_count": len(state.runs),
                "total_tool_calls": state.total_tool_calls,
            },
        )
        self._maybe_crash("after_checkpoint_before_clear_inflight")
        return self.state_path

    def clear_inflight(self, run_id: str) -> None:
        """Remove the inflight marker ONLY AFTER state.json has been durably committed."""
        marker = self.inflight_path_for(run_id)
        if marker.exists():
            marker.unlink(missing_ok=True)
            _fsync_dir(self.inflight_dir)
        legacy = self.campaign_dir / "inflight.json"
        if legacy.exists():
            legacy.unlink(missing_ok=True)
        self.append_journal("inflight_cleared", {"run_id": run_id})

    def load_state(self) -> CampaignState:
        if not self.state_path.is_file():
            raise FileNotFoundError(f"campaign state not found: {self.state_path}")
        return CampaignState.model_validate_json(self.state_path.read_text(encoding="utf-8"))

    def has_pending_inflight(self) -> bool:
        if (self.campaign_dir / "inflight.json").is_file():
            return True
        if self.inflight_dir.is_dir():
            return any(self.inflight_dir.glob("*.json"))
        return False

    def _quarantine_file(self, path: Path) -> Path:
        self.quarantine_dir.mkdir(parents=True, exist_ok=True)
        dest = self.quarantine_dir / f"{path.name}.{int(_utc_now().timestamp())}"
        os.replace(path, dest)
        return dest

    def _try_parse_evidence(
        self, ev_file: Path
    ) -> GeneratedRunEvidence | GeneratedMcpRunEvidence | None:
        try:
            raw = ev_file.read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            return GeneratedRunEvidence.model_validate_json(raw)
        except ValidationError:
            pass
        try:
            return GeneratedMcpRunEvidence.model_validate_json(raw)
        except ValidationError:
            return None

    def recover(self) -> CampaignState:
        """Reconcile orphaned evidence, corrupt temps, and unfinished inflight markers safely."""
        state = self.load_state()
        runs = list(state.runs)
        intents = list(state.intents)
        recovery_history = list(state.recovery_history)
        total_tool_calls = state.total_tool_calls
        changed = False

        # 1. Quarantine any partial *.tmp.* files left by mid-write crashes.
        for folder in (self.campaign_dir, self.runs_dir, self.inflight_dir):
            if not folder.is_dir():
                continue
            for tmp_file in sorted(folder.glob("*.tmp.*")):
                q = self._quarantine_file(tmp_file)
                recovery_history.append(
                    RecoveryEventRecord(
                        recovered_at_utc=_utc_now(),
                        run_id="none",
                        action="quarantined_corrupt_artifact",
                        detail=f"Quarantined partial temporary file to {q.name}",
                    )
                )
                changed = True

        # 1b. Quarantine any corrupted/truncated evidence JSON files in runs/.
        if self.runs_dir.is_dir():
            for ev_candidate in sorted(self.runs_dir.glob("*.json")):
                if self._try_parse_evidence(ev_candidate) is None:
                    q = self._quarantine_file(ev_candidate)
                    recovery_history.append(
                        RecoveryEventRecord(
                            recovered_at_utc=_utc_now(),
                            run_id=ev_candidate.stem,
                            action="quarantined_corrupt_artifact",
                            detail=f"Quarantined corrupted run evidence file to {q.name}",
                        )
                    )
                    changed = True

        # 2. Collect all inflight markers (both new inflight/*.json and legacy inflight.json).
        markers: list[Path] = []
        legacy = self.campaign_dir / "inflight.json"
        if legacy.is_file():
            markers.append(legacy)
        if self.inflight_dir.is_dir():
            markers.extend(sorted(self.inflight_dir.glob("*.json")))

        known_run_ids = {r.run_id for r in runs}

        for marker in markers:
            try:
                raw = json.loads(marker.read_text(encoding="utf-8"))
                spec = ComposableScenarioSpec.model_validate(raw["spec"])
                run_index = int(raw["run_index"])
                run_id = str(raw["run_id"])
                intent_raw = raw.get("intent")
                intent_kind = (
                    str(cast("dict[str, Any]", intent_raw).get("kind", "primary"))
                    if isinstance(intent_raw, dict)
                    else "primary"
                )
            except (OSError, KeyError, ValueError, ValidationError):
                q = self._quarantine_file(marker)
                recovery_history.append(
                    RecoveryEventRecord(
                        recovered_at_utc=_utc_now(),
                        run_id="unknown",
                        action="quarantined_corrupt_artifact",
                        detail=f"Quarantined unreadable inflight marker to {q.name}",
                    )
                )
                changed = True
                continue

            # Case A: Already checkpointed in state.json -> just clear stale inflight marker!
            if run_id in known_run_ids:
                marker.unlink(missing_ok=True)
                recovery_history.append(
                    RecoveryEventRecord(
                        recovered_at_utc=_utc_now(),
                        run_id=run_id,
                        action="cleared_stale_inflight",
                        detail="Run was already committed in state.json; removed redundant marker.",
                    )
                )
                changed = True
                continue

            # Case B: Non-primary probe (reproduction/attribution/minimization) interrupted.
            if intent_kind != "primary":
                marker.unlink(missing_ok=True)
                updated_intents: list[ExecutionIntentRecord] = [
                    rec.model_copy(update={"status": "interrupted"})
                    if rec.run_id == run_id
                    else rec
                    for rec in intents
                ]
                intents = updated_intents
                recovery_history.append(
                    RecoveryEventRecord(
                        recovered_at_utc=_utc_now(),
                        run_id=run_id,
                        action="marked_interrupted",
                        detail=(
                            f"Follow-up {intent_kind} probe interrupted; parent evidence preserved."
                        ),
                    )
                )
                changed = True
                continue

            # Case C: Valid orphaned evidence file already exists on disk -> replay into state!
            ev_file = self.runs_dir / f"{run_id}.json"
            parsed_ev = self._try_parse_evidence(ev_file) if ev_file.is_file() else None
            if parsed_ev is not None:
                if isinstance(parsed_ev, GeneratedRunEvidence):
                    violated = list(parsed_ev.invariants_violated)
                    evaluated = list(spec.verification.invariants) or violated
                    exec_ops = list(parsed_ev.executed_operations)
                    deliv_kinds = list(parsed_ev.delivered_fault_kinds)
                    deliv_rules = list(parsed_ev.delivered_fault_rules)
                    trust_model = parsed_ev.trust_model
                else:
                    proto = parsed_ev.protocol_report
                    violated = [k.value for k, v in proto.checks.items() if v.value == "violated"]
                    evaluated = [
                        k.value for k, v in proto.checks.items() if v.value != "undetermined"
                    ]
                    exec_ops = list(parsed_ev.executed_operations)
                    deliv_kinds = list(parsed_ev.delivered_fault_kinds)
                    deliv_rules = list(parsed_ev.delivered_fault_rules)
                    trust_model = parsed_ev.trust_model

                runs.append(
                    CampaignRunRecord(
                        run_index=run_index,
                        run_id=run_id,
                        spec_id=spec.spec_id,
                        spec_sha256=spec.canonical_sha256(),
                        status="completed",
                        verdict=parsed_ev.verdict,
                        oracle_kind=state.spec.verification_oracle,
                        scheduled_faults=parsed_ev.scheduled_faults,
                        delivered_faults=len(deliv_rules)
                        if deliv_rules
                        else parsed_ev.delivered_faults,
                        delivered_fault_events=parsed_ev.delivered_faults,
                        scheduled_fault_rules=[e.rule_id for e in spec.fault_schedule.entries],
                        delivered_fault_rules=deliv_rules,
                        delivered_fault_kinds=deliv_kinds,
                        executed_operations=exec_ops,
                        invariants_or_checks_violated=violated,
                        invariants_or_checks_evaluated=evaluated,
                        fault_combination=combination_label(spec),
                        tool_calls=parsed_ev.tool_calls,
                        duration_ms=parsed_ev.duration_ms,
                        evidence_file=str(ev_file.relative_to(self.campaign_dir)),
                        trust_model=trust_model,
                        spec=spec,
                    )
                )
                total_tool_calls += parsed_ev.tool_calls
                known_run_ids.add(run_id)
                marker.unlink(missing_ok=True)
                recovery_history.append(
                    RecoveryEventRecord(
                        recovered_at_utc=_utc_now(),
                        run_id=run_id,
                        action="replayed_orphaned_evidence",
                        detail=(
                            f"Recovered valid evidence from runs/{run_id}.json "
                            f"(verdict={parsed_ev.verdict.value}, calls={parsed_ev.tool_calls})."
                        ),
                    )
                )
                changed = True
                continue

            # Case D: Corrupt evidence file exists -> quarantine it and mark interrupted.
            if ev_file.is_file():
                q = self._quarantine_file(ev_file)
                recovery_history.append(
                    RecoveryEventRecord(
                        recovered_at_utc=_utc_now(),
                        run_id=run_id,
                        action="quarantined_corrupt_artifact",
                        detail=f"Quarantined corrupt evidence file {ev_file.name} to {q.name}",
                    )
                )

            # Case E: Unfinished in-flight run -> mark interrupted without silently repeating.
            runs.append(
                CampaignRunRecord(
                    run_index=run_index,
                    run_id=run_id,
                    spec_id=spec.spec_id,
                    spec_sha256=spec.canonical_sha256(),
                    status="interrupted",
                    verdict=None,
                    oracle_kind=state.spec.verification_oracle,
                    scheduled_faults=len(spec.fault_schedule.entries),
                    delivered_faults=0,
                    delivered_fault_events=0,
                    scheduled_fault_rules=[e.rule_id for e in spec.fault_schedule.entries],
                    fault_combination=combination_label(spec),
                    tool_calls=0,
                    duration_ms=0.0,
                    failure_classification="infrastructure_failure",
                    incomplete_observations=[
                        "Run interrupted before evidence was persisted; not silently repeated."
                    ],
                    error_message=(
                        "Scenario was in flight when campaign stopped; not silently repeated."
                    ),
                    spec=spec,
                )
            )
            known_run_ids.add(run_id)
            marker.unlink(missing_ok=True)
            recovery_history.append(
                RecoveryEventRecord(
                    recovered_at_utc=_utc_now(),
                    run_id=run_id,
                    action="marked_interrupted",
                    detail=(
                        "Marked unfinished in-flight scenario as interrupted without re-execution."
                    ),
                )
            )
            changed = True

        if state.status == "running" or changed:
            runs.sort(key=lambda r: (r.run_index, r.run_id))
            state = state.model_copy(
                update={
                    "status": "interrupted",
                    "runs": runs,
                    "intents": intents,
                    "total_tool_calls": total_tool_calls,
                    "recovery_history": recovery_history,
                    "updated_at_utc": _utc_now(),
                    "stop_reason": state.stop_reason or "recovered_after_interruption",
                }
            )
            self.commit_checkpoint(state)
            self.append_journal(
                "recovery_applied",
                {"campaign_id": state.campaign_id, "recovery_events": len(recovery_history)},
            )
        return state
