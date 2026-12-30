"""Sprint 29 regression tests: budget enforcement, 8-point crash recovery & observed coverage.

Covers Sections 3, 4, 6, and 16:
- Hard tool-call, execution, probe & minimization budgets (sequential + concurrent parallel waves)
- Never discarding already-executed work when budget is reached
- Exclusive fcntl process lock blocking concurrent resume races
- All 8 crash recovery points (including replaying valid orphaned evidence into state.runs)
- Accurate observed coverage (multi-fault partial delivery, repeated span>1 events vs rules,
  MCP executed_operations from observed ledger calls rather than fault identifiers)
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from moody_blues.campaigns.runner import (
    CampaignLockError,
    OperatorExecutionBindings,
    build_campaign_report,
    create_campaign,
    load_campaign_state,
    minimize_campaign_failure,
    recover_campaign,
    resume_campaign,
    run_campaign,
)
from moody_blues.campaigns.store import TransactionalCampaignStore, acquire_campaign_lock
from moody_blues.connectivity.discovery import (
    descriptor_from_mcp_manifest,
    descriptor_from_world,
)
from moody_blues.contracts.campaigns import (
    CampaignBudget,
    CampaignSpec,
    ReproductionPolicy,
)
from moody_blues.contracts.scenario_composition import (
    AgentCapabilityProfile,
    ComposableScenarioSpec,
    EnvironmentSpec,
    FaultSchedule,
    FaultScheduleEntry,
    ReproductionMetadata,
    ScenarioParameters,
    VerificationExpectations,
)
from moody_blues.mcp_proxy.cassette import read_cassette
from moody_blues.mcp_proxy.compiler import read_manifest
from moody_blues.world.registry import world_plugin

REPO_ROOT = Path(__file__).resolve().parents[2]


class _SimulatedCrashError(RuntimeError):
    """Deterministic crash injected at a specific transactional boundary for recovery testing."""


def _make_crash_hook(target_point: str, *, hit_on: int = 1) -> object:
    seen = [0]

    def _hook(point: str) -> None:
        if point == target_point:
            seen[0] += 1
            if seen[0] == hit_on:
                raise _SimulatedCrashError(f"simulated crash at {point}")

    return _hook


def _world_spec(
    world_type: str = "inventory",
    *,
    target_id: str = "inv_blind_retry",
    strategy: str = "coverage_directed",
    max_scenarios: int = 6,
    max_executions: int | None = None,
    max_tool_calls: int = 40,
    concurrency: int = 1,
    investigate: bool = False,
    minimize: bool = False,
    max_investigation_probes: int = 40,
    max_minimization_attempts: int = 20,
    initial_specs: list[ComposableScenarioSpec] | None = None,
) -> CampaignSpec:
    plugin = world_plugin(world_type)
    desc = descriptor_from_world(plugin)
    return CampaignSpec(
        campaign_name=f"s29-{world_type}-{strategy}",
        target_id=target_id,
        target_kind="world_reference",
        descriptor=desc,
        allowed_faults=["phantom_failure", "stale_read"],
        strategy=strategy,  # type: ignore[arg-type]
        seed=2901,
        initial_specs=initial_specs or [],
        verification_oracle="truth_oracle",
        budget=CampaignBudget(
            max_scenarios=max_scenarios,
            max_executions=max_executions,
            max_tool_calls=max_tool_calls,
            max_wall_seconds=60.0,
            concurrency_limit=concurrency,
            max_investigation_probes=max_investigation_probes,
            max_minimization_attempts=max_minimization_attempts,
        ),
        reproduction=ReproductionPolicy(
            reproduce_failures=False,
            investigate_causality=investigate,
            minimize_failures=minimize,
        ),
    )


def test_parallel_batch_never_overspends_tool_budget_or_discards_work(tmp_path: Path) -> None:
    """Adversarial parallel budget test: 4 concurrent workers under a tight 5-tool-call cap."""
    c_dir = tmp_path / "par-budget"
    spec = _world_spec(
        "crm",
        target_id="blind_retry",
        strategy="coverage_directed",
        max_scenarios=8,
        max_tool_calls=5,
        concurrency=4,
    )
    done = run_campaign(
        create_campaign(spec, c_dir),
        OperatorExecutionBindings(executor_name="blind_retry"),
        campaign_dir=c_dir,
    )
    assert done.total_tool_calls <= spec.budget.max_tool_calls
    assert done.budget_accounting is not None
    assert done.budget_accounting.total_tool_calls == done.total_tool_calls
    assert done.budget_accounting.enforcement_levels["max_tool_calls"] == "enforced_hard"
    assert (
        done.budget_accounting.enforcement_levels["max_inference_cost_usd"] == "advisory_estimate"
    )

    # Every run evidence file committed to runs/ must appear in state.runs (zero silent discards).
    run_files = sorted((c_dir / "runs").glob("*.json"))
    assert len(run_files) == len([r for r in done.runs if r.status == "completed"])
    assert sum(r.tool_calls for r in done.runs) == done.total_tool_calls


def test_execution_and_followup_probe_and_minimization_budgets_enforced(tmp_path: Path) -> None:
    c_dir = tmp_path / "followup-budget"
    spec = _world_spec(
        "inventory",
        target_id="inv_blind_retry",
        strategy="trace_aware",
        max_scenarios=4,
        max_executions=3,
        max_tool_calls=20,
        investigate=True,
        minimize=True,
        max_investigation_probes=1,
        max_minimization_attempts=1,
    )
    done = run_campaign(
        create_campaign(spec, c_dir),
        OperatorExecutionBindings(executor_name="inv_blind_retry"),
        campaign_dir=c_dir,
    )
    assert done.budget_accounting is not None
    assert done.budget_accounting.total_executions <= 3
    assert done.budget_accounting.investigation_probes <= 1
    assert done.budget_accounting.minimization_executions <= 1
    assert done.budget_accounting.total_tool_calls <= 20

    # Explicit post-campaign minimize_campaign_failure also respects campaign budget by default.
    if done.knowledge.verified_failure_signatures:
        sig_id = next(iter(done.knowledge.verified_failure_signatures))
        m_rep = minimize_campaign_failure(
            c_dir,
            signature_id=sig_id,
            bindings=OperatorExecutionBindings(executor_name="inv_blind_retry"),
            max_attempts=5,
        )
        after = load_campaign_state(c_dir)
        assert after.budget_accounting is not None
        assert after.budget_accounting.total_executions <= 3
        assert m_rep.signature_id == sig_id


def test_concurrent_resume_prevented_by_exclusive_lock(tmp_path: Path) -> None:
    c_dir = tmp_path / "lock-test"
    spec = _world_spec("inventory", max_scenarios=2)
    create_campaign(spec, c_dir)
    with acquire_campaign_lock(c_dir), pytest.raises(CampaignLockError):
        resume_campaign(c_dir, OperatorExecutionBindings(executor_name="inv_blind_retry"))


@pytest.mark.parametrize(
    ("crash_point", "hit_on", "expected_action"),
    [
        ("before_intent", 1, None),
        ("after_intent_before_execution", 1, "marked_interrupted"),
        ("before_evidence_persist", 1, "marked_interrupted"),
        # Sprint 30 fix: during_evidence_persist now triggers mid-write before os.replace,
        # leaving a partial .tmp file that recovery quarantines while marking the run interrupted.
        ("during_evidence_persist", 1, "quarantined_corrupt_artifact"),
        ("after_evidence_before_checkpoint", 1, "replayed_orphaned_evidence"),
        ("after_checkpoint_before_clear_inflight", 2, "cleared_stale_inflight"),
    ],
)
def test_transactional_crash_recovery_points(
    tmp_path: Path, crash_point: str, hit_on: int, expected_action: str | None
) -> None:
    """Crash campaign across sequential write windows: zero lost evidence, zero silent repeats."""
    c_dir = tmp_path / f"crash-{crash_point}"
    spec = _world_spec("inventory", strategy="trace_aware", max_scenarios=3, max_tool_calls=60)
    state = create_campaign(spec, c_dir)

    with pytest.raises(_SimulatedCrashError):
        run_campaign(
            state,
            OperatorExecutionBindings(
                executor_name="inv_blind_retry",
                crash_hook=_make_crash_hook(crash_point, hit_on=hit_on),  # type: ignore[arg-type]
            ),
            campaign_dir=c_dir,
        )

    recovered = recover_campaign(c_dir)
    assert recovered.status == "interrupted"
    if expected_action is not None:
        assert any(ev.action == expected_action for ev in recovered.recovery_history)
    if expected_action == "replayed_orphaned_evidence":
        assert any(r.status == "completed" for r in recovered.runs)
        assert recovered.total_tool_calls > 0
    if expected_action == "cleared_stale_inflight":
        assert len([r for r in recovered.runs if r.status == "completed"]) == 1

    # Hash-chained journal must exist and be non-empty.
    store = TransactionalCampaignStore(c_dir)
    assert store.read_journal()
    assert not store.has_pending_inflight()

    # Resuming completes cleanly without duplicating recovered runs.
    resumed = resume_campaign(c_dir, OperatorExecutionBindings(executor_name="inv_blind_retry"))
    assert resumed.status == "completed"
    run_ids = [r.run_id for r in resumed.runs]
    assert len(run_ids) == len(set(run_ids))


def test_crash_during_followup_probe_and_concurrent_execution_recovery(tmp_path: Path) -> None:
    """Crash points 7 & 8: during attribution/minimization probe and during parallel wave."""
    # Point 7: crash on the 2nd intent (attribution probe right after run #1 committed).
    c_probe = tmp_path / "crash-probe"
    spec_p = _world_spec(
        "inventory",
        strategy="trace_aware",
        max_scenarios=2,
        max_tool_calls=60,
        investigate=True,
    )
    with pytest.raises(_SimulatedCrashError):
        run_campaign(
            create_campaign(spec_p, c_probe),
            OperatorExecutionBindings(
                executor_name="inv_blind_retry",
                crash_hook=_make_crash_hook("after_intent_before_execution", hit_on=2),  # type: ignore[arg-type]
            ),
            campaign_dir=c_probe,
        )
    rec_p = recover_campaign(c_probe)
    # Primary run #1 remained intact; only the probe intent was marked interrupted.
    assert len([r for r in rec_p.runs if r.status == "completed"]) == 1
    assert any(ev.action == "marked_interrupted" for ev in rec_p.recovery_history)

    # Point 8: crash mid-parallel batch after 2 concurrent intents were recorded.
    c_par = tmp_path / "crash-parallel"
    spec_par = _world_spec(
        "crm",
        target_id="blind_retry",
        strategy="coverage_directed",
        max_scenarios=4,
        max_tool_calls=60,
        concurrency=2,
    )
    with pytest.raises(_SimulatedCrashError):
        run_campaign(
            create_campaign(spec_par, c_par),
            OperatorExecutionBindings(
                executor_name="blind_retry",
                crash_hook=_make_crash_hook("after_evidence_before_checkpoint", hit_on=1),  # type: ignore[arg-type]
            ),
            campaign_dir=c_par,
        )
    rec_par = recover_campaign(c_par)
    # Worker #1's orphaned evidence is replayed; worker #2 is reconciled cleanly (zero lost work).
    assert any(ev.action == "replayed_orphaned_evidence" for ev in rec_par.recovery_history)
    assert any(r.status == "completed" for r in rec_par.runs)
    assert not TransactionalCampaignStore(c_par).has_pending_inflight()


def test_observed_coverage_multi_fault_partial_delivery_and_mcp_tool_traces(tmp_path: Path) -> None:
    """Section 6: partial delivery in multi-fault spec must NOT credit undelivered fault rules."""
    plugin = world_plugin("inventory")
    desc = descriptor_from_world(plugin)
    # inv_trusting calls reserve_stock once and NEVER calls a read tool afterwards, so
    # phantom_failure fires (call 1), while stale_read NEVER fires!
    two_fault = ComposableScenarioSpec(
        spec_id="two-fault-partial",
        environment=EnvironmentSpec(kind="world", target_ref="inventory", world_type="inventory"),
        agent_capabilities=AgentCapabilityProfile(
            protocol="mb-agent/1",
            declared_capabilities=["tools"],
            allowed_tools=list(plugin.descriptor.tools),
        ),
        parameters=ScenarioParameters(seed=29, initial_state_ref="ample-stock"),
        fault_schedule=FaultSchedule(
            entries=[
                FaultScheduleEntry(
                    rule_id="pf-reserve-1",
                    fault_kind="phantom_failure",
                    target_tool="reserve_stock",
                    trigger_on_call=1,
                    error_code="timeout",
                    sequence_order=0,
                ),
                FaultScheduleEntry(
                    rule_id="sr-read-unreached",
                    fault_kind="stale_read",
                    target_tool="read",
                    trigger_on_call=5,
                    span=2,
                    sequence_order=1,
                ),
            ]
        ),
        execution_boundaries=desc.safe_boundaries,
        verification=VerificationExpectations(
            oracle_kind="truth_oracle", invariants=list(desc.verification.invariants)
        ),
        reproduction=ReproductionMetadata(generator_id="test", generator_version="1.0.0", seed=29),
    )
    c_dir = tmp_path / "cov-partial"
    cmp_spec = _world_spec(
        "inventory",
        target_id="inv_trusting",
        strategy="fixed",
        max_scenarios=1,
        initial_specs=[two_fault],
    )
    done = run_campaign(
        create_campaign(cmp_spec, c_dir),
        OperatorExecutionBindings(executor_name="inv_trusting"),
        campaign_dir=c_dir,
    )
    run = done.runs[0]
    assert run.scheduled_fault_rules == ["pf-reserve-1", "sr-read-unreached"]
    assert run.delivered_fault_rules == ["pf-reserve-1"]
    assert run.delivered_fault_kinds == ["phantom_failure"]
    assert "stale_read" not in run.delivered_fault_kinds

    rep = build_campaign_report(done)
    assert rep.scheduled_fault_rules == 2
    assert rep.delivered_fault_rules == 1
    assert rep.delivered_fault_rate == 0.5
    assert rep.delivered_fault_coverage == 0.5
    assert "undelivered_fault_kind:stale_read" in rep.remaining_unexplored_conditions

    # MCP campaign: executed_operations must contain ACTUAL observed tool names (create_order),
    # NOT fault rule IDs or fault kinds.
    manifest_path = REPO_ROOT / "examples" / "mcp-proxy" / "moody-blues.yaml"
    agent_script = REPO_ROOT / "examples" / "mcp-proxy" / "scripted_agent.py"
    cassette_path = tmp_path / "orders.cassette.json"
    rec = subprocess.run(  # noqa: S603 - bundled example recording script, shell=False
        [sys.executable, str(agent_script), "--record", str(cassette_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert rec.returncode == 0, rec.stderr
    manifest = read_manifest(manifest_path)
    mcp_desc = descriptor_from_mcp_manifest(
        manifest, mode="mcp_replay", cassette=read_cassette(cassette_path)
    )
    mcp_cmp = CampaignSpec(
        campaign_name="mcp-cov-check",
        target_id="orders-naive",
        target_kind="mcp_replay",
        descriptor=mcp_desc,
        allowed_faults=["phantom_failure"],
        strategy="trace_aware",
        seed=29,
        verification_oracle="protocol_oracle",
        budget=CampaignBudget(max_scenarios=1, max_tool_calls=20),
        reproduction=ReproductionPolicy(reproduce_failures=False, investigate_causality=False),
    )
    mcp_dir = tmp_path / "mcp-cov"
    mcp_done = run_campaign(
        create_campaign(mcp_cmp, mcp_dir),
        OperatorExecutionBindings(
            mcp_manifest_path=manifest_path,
            cassette_path=cassette_path,
            agent_command=[sys.executable, str(agent_script)],
        ),
        campaign_dir=mcp_dir,
    )
    mcp_run = mcp_done.runs[0]
    assert "create_order" in mcp_run.executed_operations
    assert "phantom_failure" not in mcp_run.executed_operations
    assert mcp_run.trust_model == "trusted_operator_host"
    assert mcp_done.budget_accounting is not None
    assert mcp_done.budget_accounting.enforcement_levels["max_tool_calls"] == "post_call_accounted"
