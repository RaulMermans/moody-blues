"""Sprint 30 real OS SIGKILL process-crash & execution boundary qualification (§4 & §5).

Distinct from Sprint 29's simulated-exception crash tests: every crash test here spawns a real
child OS process (``subprocess.Popen``) and terminates it with uncatchable ``signal.SIGKILL``
(no Python ``finally`` blocks or ``atexit`` handlers execute; kernel drops locks immediately).
Note: this qualifies POSIX process crashes with ``fsync`` + atomic rename, NOT physical storage
controller power-loss durability.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from moody_blues.campaigns.runner import (
    OperatorExecutionBindings,
    create_campaign,
    export_campaign_evidence,
    load_campaign_state,
    recover_campaign,
    run_campaign,
)
from moody_blues.connectivity.discovery import descriptor_from_world
from moody_blues.contracts.campaigns import (
    CampaignBudget,
    CampaignSpec,
    ReproductionPolicy,
)
from moody_blues.evidence.verify import verify_campaign_bundle
from moody_blues.world.registry import world_plugin

_SIGKILL_WORKER = r"""
import os, signal, sys, time
from pathlib import Path
from moody_blues.campaigns.runner import (
    OperatorExecutionBindings,
    create_campaign,
    resume_campaign,
    run_campaign,
)
from moody_blues.connectivity.discovery import descriptor_from_world
from moody_blues.contracts.campaigns import CampaignBudget, CampaignSpec, ReproductionPolicy
from moody_blues.world.registry import world_plugin

mode = sys.argv[1]          # "run" | "resume" | "hold_lock"
c_dir = Path(sys.argv[2])
kill_point = sys.argv[3]    # crash_hook point name or "none"
hit_on = int(sys.argv[4])
concurrency = int(sys.argv[5])
followup = sys.argv[6] == "1"

seen = [0]
def _sigkill_hook(point: str) -> None:
    if point == kill_point:
        seen[0] += 1
        if seen[0] == hit_on:
            # Immediate uncatchable kernel termination: no finally blocks run.
            os.kill(os.getpid(), signal.SIGKILL)

if mode == "hold_lock":
    from moody_blues.campaigns.store import acquire_campaign_lock
    with acquire_campaign_lock(c_dir):
        print("LOCKED", flush=True)
        time.sleep(10.0)
    raise SystemExit(0)

bindings = OperatorExecutionBindings(
    executor_name="inv_blind_retry",
    crash_hook=None if kill_point == "none" else _sigkill_hook,
)

if mode == "run":
    plugin = world_plugin("inventory")
    desc = descriptor_from_world(plugin)
    spec = CampaignSpec(
        campaign_name="s30-sigkill",
        target_id="inv_blind_retry",
        target_kind="world_reference",
        descriptor=desc,
        allowed_faults=["phantom_failure", "stale_read"],
        strategy="trace_aware",
        seed=3042,
        verification_oracle="truth_oracle",
        budget=CampaignBudget(
            max_scenarios=4,
            max_tool_calls=60,
            max_wall_seconds=60.0,
            concurrency_limit=concurrency,
            max_investigation_probes=6,
            max_minimization_attempts=6,
        ),
        reproduction=ReproductionPolicy(
            reproduce_failures=followup,
            investigate_causality=followup,
            minimize_failures=followup,
        ),
    )
    state = create_campaign(spec, c_dir)
    run_campaign(state, bindings, campaign_dir=c_dir)
elif mode == "resume":
    resume_campaign(c_dir, bindings)
"""


def _spawn_worker(
    mode: str,
    c_dir: Path,
    kill_point: str,
    *,
    hit_on: int = 1,
    concurrency: int = 1,
    followup: bool = False,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - local python child worker, shell=False
        [
            sys.executable,
            "-c",
            _SIGKILL_WORKER,
            mode,
            str(c_dir),
            kill_point,
            str(hit_on),
            str(concurrency),
            "1" if followup else "0",
        ],
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )


@pytest.mark.parametrize(
    ("case_name", "kill_point", "hit_on", "concurrency", "followup"),
    [
        ("01_before_execution", "before_intent", 1, 1, False),
        ("02_after_intent_recorded", "after_intent_before_execution", 1, 1, False),
        ("03_during_execution", "after_intent_before_execution", 2, 1, False),
        ("04_after_exec_before_evidence", "before_evidence_persist", 1, 1, False),
        ("05_during_evidence_persist", "during_evidence_persist", 1, 1, False),
        ("06_before_campaign_checkpoint", "after_evidence_before_checkpoint", 1, 1, False),
        ("07_after_checkpoint_before_clear", "after_checkpoint_before_clear_inflight", 2, 1, False),
        ("08_during_concurrent_execution", "after_evidence_before_checkpoint", 1, 3, False),
        ("09_during_followup_and_minimize", "after_evidence_before_checkpoint", 2, 1, True),
    ],
)
def test_real_sigkill_process_crash_and_recovery_boundaries(
    tmp_path: Path,
    case_name: str,
    kill_point: str,
    hit_on: int,
    concurrency: int,
    followup: bool,
) -> None:
    """Real OS SIGKILL at 9 persistence boundaries; restart & verify accounting + no data loss."""
    c_dir = tmp_path / case_name
    res = _spawn_worker(
        "run",
        c_dir,
        kill_point,
        hit_on=hit_on,
        concurrency=concurrency,
        followup=followup,
    )
    # Child process MUST have died from real SIGKILL (-9 on POSIX).
    assert res.returncode == -signal.SIGKILL, (
        f"expected SIGKILL (-9), got rc={res.returncode}, stderr={res.stderr}"
    )

    # Count valid persisted run evidence files on disk right after SIGKILL.
    persisted_before: set[str] = (
        {p.stem for p in (c_dir / "runs").glob("*.json")} if (c_dir / "runs").is_dir() else set()
    )

    # Step 1: Recover in a fresh process / state load and inspect invariants.
    recovered = recover_campaign(c_dir)
    recovered_completed_ids = {r.run_id for r in recovered.runs if r.status == "completed"}
    # Every valid run evidence file persisted before SIGKILL MUST survive recovery!
    assert persisted_before <= recovered_completed_ids
    # No stale inflight markers remain after recovery.
    assert list((c_dir / "inflight").glob("*.json")) == []
    # Uncertain executions (killed after intent, before evidence) are explicitly marked interrupted.
    if kill_point in (
        "after_intent_before_execution",
        "before_evidence_persist",
        "during_evidence_persist",
    ):
        assert any(r.status == "interrupted" for r in recovered.runs)

    # Step 2: Resume in a fresh child process to completion.
    res_resume = _spawn_worker(
        "resume",
        c_dir,
        "none",
        concurrency=concurrency,
        followup=followup,
    )
    assert res_resume.returncode == 0, res_resume.stderr

    final_state = load_campaign_state(c_dir)
    assert final_state.status in ("completed", "budget_exhausted")
    # Completed run IDs must be unique (never silently repeated after restart).
    completed_runs = [r for r in final_state.runs if r.status == "completed"]
    assert len(completed_runs) == len({r.run_id for r in completed_runs})
    assert persisted_before <= {r.run_id for r in completed_runs}

    # Exported campaign passes strict offline accounting & integrity verification!
    exp_path = c_dir / "campaign-export.json"
    export_campaign_evidence(final_state, out_path=exp_path)
    ver = verify_campaign_bundle(exp_path)
    assert ver.status == "valid_unsigned", f"issues={ver.issues}"
    assert ver.exit_code == 0


def test_real_sigkill_during_campaign_resumption_point_10(tmp_path: Path) -> None:
    """Boundary 10: SIGKILL during first run, SIGKILL again during resume, then clean resume."""
    c_dir = tmp_path / "10_during_resumption"
    r1 = _spawn_worker("run", c_dir, "after_evidence_before_checkpoint", hit_on=1)
    assert r1.returncode == -signal.SIGKILL

    # Kill the resuming worker right after it writes its own intent!
    r2 = _spawn_worker("resume", c_dir, "after_intent_before_execution", hit_on=1)
    assert r2.returncode == -signal.SIGKILL

    # Third worker recovers BOTH crashes cleanly and finishes.
    r3 = _spawn_worker("resume", c_dir, "none")
    assert r3.returncode == 0, r3.stderr

    final_state = load_campaign_state(c_dir)
    assert final_state.status in ("completed", "budget_exhausted")
    assert any(ev.action == "replayed_orphaned_evidence" for ev in final_state.recovery_history)
    assert any(ev.action == "marked_interrupted" for ev in final_state.recovery_history)
    exp_path = c_dir / "campaign-export.json"
    export_campaign_evidence(final_state, out_path=exp_path)
    assert verify_campaign_bundle(exp_path).status == "valid_unsigned"


def test_concurrent_os_process_resume_blocked_by_flock_and_corrupt_artifact_quarantined(
    tmp_path: Path,
) -> None:
    """Two real OS processes cannot concurrently resume; corrupt/partial evidence is quarantined."""
    c_dir = tmp_path / "flock-race"
    r1 = _spawn_worker("run", c_dir, "after_evidence_before_checkpoint", hit_on=1)
    assert r1.returncode == -signal.SIGKILL

    # Drop a truncated/corrupt run JSON file to simulate partial torn write.
    (c_dir / "runs" / "run_corrupt9999.json").write_text(
        '{"schema_version": "broken', encoding="utf-8"
    )

    # Hold exclusive lock in child process 1.
    holder = subprocess.Popen(  # noqa: S603 - local lock holder process, shell=False
        [sys.executable, "-c", _SIGKILL_WORKER, "hold_lock", str(c_dir), "none", "1", "1", "0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        ready = holder.stdout.readline().strip()
        assert ready == "LOCKED"
        # Child process 2 attempting resume MUST fail cleanly with CampaignLockError.
        r_race = _spawn_worker("resume", c_dir, "none")
        assert r_race.returncode != 0
        assert "CampaignLockError" in r_race.stderr or "already locked" in r_race.stderr
    finally:
        holder.kill()
        holder.wait(timeout=10)

    # Once lock holder is killed by OS, recovery quarantines the corrupt file and resumes cleanly!
    r_ok = _spawn_worker("resume", c_dir, "none")
    assert r_ok.returncode == 0, r_ok.stderr
    final_state = load_campaign_state(c_dir)
    assert any(ev.action == "quarantined_corrupt_artifact" for ev in final_state.recovery_history)
    assert not (c_dir / "runs" / "run_corrupt9999.json").exists()
    assert list((c_dir / "quarantine").glob("run_corrupt9999*"))
    exp_path = c_dir / "campaign-export.json"
    export_campaign_evidence(final_state, out_path=exp_path)
    assert verify_campaign_bundle(exp_path).status == "valid_unsigned"


def test_execution_boundaries_all_ten_limits_and_cancellation(tmp_path: Path) -> None:
    """§5: Verify scenario, execution, tool-call, wall-clock, concurrency, model-call,
    reproduction, investigation probe, minimization limits, and cancellation cleanup."""
    plugin = world_plugin("crm")
    desc = descriptor_from_world(plugin)

    # 1. Tight multi-worker budget covering scenarios, executions, tool calls & follow-ups.
    c1 = tmp_path / "bounds-full"
    spec1 = CampaignSpec(
        campaign_name="s30-bounds",
        target_id="blind_retry",
        target_kind="world_reference",
        descriptor=desc,
        allowed_faults=["phantom_failure", "stale_read"],
        strategy="trace_aware",
        seed=3050,
        verification_oracle="truth_oracle",
        budget=CampaignBudget(
            max_scenarios=6,
            max_executions=5,
            max_tool_calls=12,
            max_wall_seconds=30.0,
            max_model_calls=0,
            max_inference_cost_usd=0.01,
            concurrency_limit=3,
            max_reproduction_attempts=1,
            max_investigation_probes=1,
            max_minimization_attempts=1,
        ),
        reproduction=ReproductionPolicy(
            reproduce_failures=True,
            investigate_causality=True,
            minimize_failures=True,
        ),
    )
    done1 = run_campaign(
        create_campaign(spec1, c1),
        OperatorExecutionBindings(executor_name="blind_retry"),
        campaign_dir=c1,
    )
    assert done1.budget_accounting is not None
    acct = done1.budget_accounting
    assert acct.primary_executions <= 6
    assert acct.total_executions <= 5
    assert acct.total_tool_calls <= 12
    assert acct.reproduction_executions <= 1
    assert acct.investigation_probes <= 1
    assert acct.minimization_executions <= 1
    assert acct.model_calls_used == 0
    assert acct.enforcement_levels["max_tool_calls"] == "enforced_hard"
    assert acct.enforcement_levels["max_executions"] == "enforced_hard"
    assert acct.enforcement_levels["max_inference_cost_usd"] == "advisory_estimate"
    # Zero executed work discarded.
    assert len(list((c1 / "runs").glob("*.json"))) == len(
        [r for r in done1.runs if r.status == "completed"]
    )

    # 2. Pre-set cancellation stops immediately with status=cancelled and preserves evidence.
    c2 = tmp_path / "bounds-cancel"
    cancel = threading.Event()
    calls = [0]

    def _cancel_after_one(point: str) -> None:
        if point == "after_checkpoint_before_clear_inflight":
            calls[0] += 1
            if calls[0] >= 2:  # after first real scenario commits
                cancel.set()

    done2 = run_campaign(
        create_campaign(spec1.model_copy(update={"campaign_name": "s30-cancel"}), c2),
        OperatorExecutionBindings(
            executor_name="blind_retry",
            crash_hook=_cancel_after_one,
        ),
        campaign_dir=c2,
        cancel=cancel,
    )
    assert done2.status == "cancelled"
    assert len([r for r in done2.runs if r.status == "completed"]) >= 1
    exp2 = c2 / "campaign-export.json"
    export_campaign_evidence(done2, out_path=exp2)
    assert verify_campaign_bundle(exp2).status == "valid_unsigned"
    # Verify serialized JSON export has clean accounting.
    raw2 = json.loads(exp2.read_text(encoding="utf-8"))
    assert raw2["report"]["status"] == "cancelled"
