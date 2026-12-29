"""Sprint 28 qualification & safety regression tests for adaptive testing campaigns.

Exercises:
- Campaign lifecycle (created, validated, running, paused, resumed, cancelled, budget_exhausted,
  interrupted, completed) and atomic per-run checkpoint persistence
- Safe crash recovery without silently repeating in-flight scenarios
- Deterministic adaptive exploration, SelectionDecision audit trail, and knowledge updates
- Failure signatures, controlled causal attribution, and bounded scenario minimization
- Optional constrained model proposer (labeled offline_fixture) + malicious proposal rejection
- External mb-agent/1 agent campaigns (in-repo LocalProcessRunner test double)
- External MCP consumer campaigns on offline replay cassettes
- Concurrent campaign isolation & bounded parallel execution
- Portable redacted CampaignEvidenceExport & tamper detection
- Headless CLI onboarding workflow (campaign-init -> run -> status -> report -> minimize)
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from moody_blues.campaigns.investigation import ProbeOutcome, minimize_failure
from moody_blues.campaigns.model_proposer import (
    ScriptedProposalFixture,
    request_validated_model_proposals,
)
from moody_blues.campaigns.runner import (
    CampaignConfigurationError,
    OperatorExecutionBindings,
    build_campaign_report,
    create_campaign,
    export_campaign_evidence,
    load_campaign_state,
    recover_campaign,
    resume_campaign,
    run_campaign,
    validate_campaign,
    verify_campaign_export_integrity,
)
from moody_blues.campaigns.signatures import build_failure_signature
from moody_blues.cli import main as cli_main
from moody_blues.connectivity.discovery import (
    descriptor_from_mcp_manifest,
    descriptor_from_world,
)
from moody_blues.contracts.campaigns import (
    CampaignBudget,
    CampaignSpec,
    ReproductionPolicy,
    StoppingConditions,
)
from moody_blues.contracts.oracle import Verdict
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
from tests.external.conftest import LocalProcessRunner

REPO_ROOT = Path(__file__).resolve().parents[2]


def _world_campaign_spec(
    world_type: str = "inventory",
    *,
    target_id: str = "inv_blind_retry",
    target_kind: str = "world_reference",
    strategy: str = "adaptive_deterministic",
    max_scenarios: int = 5,
    max_tool_calls: int = 80,
    max_model_calls: int = 0,
    concurrency: int = 1,
    investigate: bool = True,
    minimize: bool = False,
    stop_on_first_critical: bool = False,
) -> CampaignSpec:
    plugin = world_plugin(world_type)
    desc = descriptor_from_world(plugin)
    return CampaignSpec(
        campaign_name=f"test-{world_type}-{strategy}",
        target_id=target_id,
        target_kind=target_kind,  # type: ignore[arg-type]
        descriptor=desc,
        allowed_faults=["phantom_failure", "stale_read"],
        strategy=strategy,  # type: ignore[arg-type]
        seed=2801,
        verification_oracle="truth_oracle",
        budget=CampaignBudget(
            max_scenarios=max_scenarios,
            max_tool_calls=max_tool_calls,
            max_wall_seconds=60.0,
            max_model_calls=max_model_calls,
            concurrency_limit=concurrency,
            max_complexity=2,
        ),
        stopping=StoppingConditions(stop_on_first_critical=stop_on_first_critical),
        reproduction=ReproductionPolicy(
            reproduce_failures=True,
            investigate_causality=investigate,
            minimize_failures=minimize,
            max_minimization_attempts=8,
        ),
    )


def test_campaign_lifecycle_pause_resume_and_adaptive_audit(tmp_path: Path) -> None:
    c_dir = tmp_path / "cmp-adaptive"
    spec = _world_campaign_spec("inventory", max_scenarios=4, investigate=True, minimize=True)
    bindings_pause = OperatorExecutionBindings(executor_name="inv_blind_retry", pause_after_runs=2)

    state = create_campaign(spec, c_dir)
    assert state.status == "created"
    state = validate_campaign(state, bindings_pause, campaign_dir=c_dir)
    assert state.status == "validated"

    paused = run_campaign(state, bindings_pause, campaign_dir=c_dir)
    assert paused.status == "paused"
    assert len(paused.runs) == 2
    assert (c_dir / "state.json").is_file()
    for r in paused.runs:
        assert r.evidence_file is not None
        assert (c_dir / r.evidence_file).is_file()
        assert r.selection is not None
        assert r.selection.strategy == "adaptive_deterministic"

    # Resume with fresh operator bindings and run to completion.
    bindings_full = OperatorExecutionBindings(executor_name="inv_blind_retry")
    done = resume_campaign(c_dir, bindings_full)
    assert done.status in ("completed", "budget_exhausted")
    assert len(done.runs) >= 3
    assert done.knowledge.observed_traces
    assert done.knowledge.verified_failure_signatures
    assert done.attributions

    report = build_campaign_report(done)
    assert report.oracle_kind == "truth_oracle"
    assert report.unique_verified_failures >= 1
    assert report.fault_induced_failures >= 1
    assert report.reproduction_rate == 1.0

    # Export portable redacted bundle and check tamper resistance.
    export_path = tmp_path / "export.json"
    exported = export_campaign_evidence(done, out_path=export_path)
    assert not exported.contains_unredacted_payloads
    assert verify_campaign_export_integrity(exported, spec)
    tampered_spec = spec.model_copy(update={"seed": 9999})
    assert not verify_campaign_export_integrity(exported, tampered_spec)


def test_campaign_crash_recovery_marks_inflight_interrupted_without_reexecuting(
    tmp_path: Path,
) -> None:
    c_dir = tmp_path / "cmp-recover"
    spec = _world_campaign_spec("crm", target_id="blind_retry", max_scenarios=3, investigate=False)
    bindings = OperatorExecutionBindings(executor_name="blind_retry", pause_after_runs=1)
    state = create_campaign(spec, c_dir)
    state = validate_campaign(state, bindings, campaign_dir=c_dir)
    state = run_campaign(state, bindings, campaign_dir=c_dir)
    assert len(state.runs) == 1

    # Simulate an abrupt crash mid-run #2 with an inflight marker left behind.
    inflight_spec = state.runs[0].spec.model_copy(update={"spec_id": "inflight-crash-sim"})
    (c_dir / "inflight.json").write_text(
        json.dumps(
            {
                "run_index": 2,
                "run_id": "run_002_crashsim",
                "spec": inflight_spec.model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )
    recovered = recover_campaign(c_dir)
    assert recovered.status == "interrupted"
    assert not (c_dir / "inflight.json").exists()
    assert any(r.run_id == "run_002_crashsim" and r.status == "interrupted" for r in recovered.runs)

    # Resuming preserves the interrupted record rather than silently overwriting/re-running it.
    resumed = resume_campaign(c_dir, OperatorExecutionBindings(executor_name="blind_retry"))
    assert resumed.status == "completed"
    assert any(r.run_id == "run_002_crashsim" and r.status == "interrupted" for r in resumed.runs)


def test_campaign_budget_exhaustion_cancellation_and_early_stop(tmp_path: Path) -> None:
    # 1. Hard tool-call budget stops execution cleanly.
    c_budget = tmp_path / "cmp-budget"
    spec_b = _world_campaign_spec(
        "crm", target_id="blind_retry", max_scenarios=10, max_tool_calls=2, investigate=False
    )
    st_b = run_campaign(
        create_campaign(spec_b, c_budget),
        OperatorExecutionBindings(executor_name="blind_retry"),
        campaign_dir=c_budget,
    )
    assert st_b.status == "budget_exhausted"
    assert st_b.stop_reason == "max_tool_calls_reached"

    # 2. Pre-set cancellation event halts before running any scenarios.
    c_cancel = tmp_path / "cmp-cancel"
    cancel = threading.Event()
    cancel.set()
    st_c = run_campaign(
        create_campaign(spec_b, c_cancel),
        OperatorExecutionBindings(executor_name="blind_retry"),
        campaign_dir=c_cancel,
        cancel=cancel,
    )
    assert st_c.status == "cancelled"
    assert len(st_c.runs) == 0

    # 3. stop_on_first_critical stops immediately upon discovering a critical violation.
    c_crit = tmp_path / "cmp-crit"
    spec_crit = _world_campaign_spec(
        "inventory",
        target_id="inv_blind_retry",
        max_scenarios=8,
        investigate=False,
        stop_on_first_critical=True,
    )
    st_crit = run_campaign(
        create_campaign(spec_crit, c_crit),
        OperatorExecutionBindings(executor_name="inv_blind_retry"),
        campaign_dir=c_crit,
    )
    assert st_crit.status == "completed"
    assert st_crit.stop_reason is not None
    assert st_crit.stop_reason.startswith("stop_on_first_critical:")
    assert len(st_crit.runs) < 8


def test_scenario_minimization_reduces_compound_fault_spec_preserving_oracle() -> None:
    plugin = world_plugin("inventory")
    desc = descriptor_from_world(plugin)
    compound = ComposableScenarioSpec(
        spec_id="compound-inv-fail",
        environment=EnvironmentSpec(kind="world", target_ref="inventory", world_type="inventory"),
        agent_capabilities=AgentCapabilityProfile(
            protocol="mb-agent/1",
            declared_capabilities=["tools"],
            allowed_tools=list(plugin.descriptor.tools),
        ),
        parameters=ScenarioParameters(
            seed=42,
            initial_state_ref="multi-sku-catalog",
            parameter_overrides={
                "total_stock": 8,
                "requested_qty": 2,
                "preexisting_reserved_qty": 2,
                "initial_records_count": 2,
            },
        ),
        fault_schedule=FaultSchedule(
            entries=[
                FaultScheduleEntry(
                    rule_id="pf-reserve",
                    fault_kind="phantom_failure",
                    target_tool="reserve_stock",
                    trigger_on_call=1,
                    error_code="timeout",
                    sequence_order=0,
                ),
                FaultScheduleEntry(
                    rule_id="sr-reads",
                    fault_kind="stale_read",
                    target_tool="read",
                    trigger_on_call=1,
                    span=3,
                    sequence_order=1,
                ),
            ]
        ),
        execution_boundaries=desc.safe_boundaries,
        verification=VerificationExpectations(
            oracle_kind="truth_oracle", invariants=list(desc.verification.invariants)
        ),
        reproduction=ReproductionMetadata(generator_id="test", generator_version="1.0.0", seed=42),
    )
    from moody_blues.scenarios.world_adapter import execute_world_spec

    orig_ev, orig_rep = execute_world_spec(compound, "inv_blind_retry")
    assert orig_ev.verdict is Verdict.VIOLATION
    sig = build_failure_signature(
        target_id="inv_blind_retry",
        environment_id=desc.environment_id,
        oracle_kind="truth_oracle",
        invariants_or_checks=[str(i) for i in orig_rep.oracle.invariants_violated],
        fault_combination="phantom_failure+stale_read",
        classification="fault_induced",
        run_id="run_001",
    )

    def _probe(cand: ComposableScenarioSpec) -> ProbeOutcome:
        ev, rep = execute_world_spec(cand, "inv_blind_retry")
        return ProbeOutcome(
            verdict=ev.verdict,
            delivered_faults=ev.delivered_faults,
            invariants_or_checks_violated=[str(i) for i in rep.oracle.invariants_violated],
            tool_calls=ev.tool_calls,
        )

    m_report, calls = minimize_failure(
        signature=sig,
        original_spec=compound,
        original_run_id="run_001",
        probe=_probe,
        max_attempts=10,
        world_plugin=plugin,
    )
    assert calls > 0
    assert m_report.reduction_achieved is True
    assert m_report.original_fault_count == 2
    assert m_report.minimized_fault_count == 1
    assert (
        m_report.minimized_spec.verification == compound.verification
    )  # Oracle invariants untouched
    assert m_report.attempts


def test_model_proposer_accepts_valid_and_rejects_malicious_proposals(tmp_path: Path) -> None:
    plugin = world_plugin("inventory")
    spec = _world_campaign_spec(
        "inventory",
        strategy="model_assisted",
        max_scenarios=2,
        max_model_calls=2,
        investigate=False,
    )
    # 1. Malformed JSON is rejected without repair.
    bad_json_model = ScriptedProposalFixture(["{not valid json!!!"])
    res_bad = request_validated_model_proposals(
        model=bad_json_model,
        campaign=spec,
        knowledge=create_campaign(spec, tmp_path / "m1").knowledge,
        step_index=1,
        world_plugin=plugin,
    )
    assert res_bad.rejected_count == 1
    assert not res_bad.accepted_specs

    # 2. Mixed batch: one valid proposal, one disallowed fault, and one unknown state variant.
    mixed_payload = json.dumps(
        {
            "proposals": [
                {
                    "rationale": "Test phantom_failure on reserve_stock call 1",
                    "initial_state_ref": "ample-stock",
                    "faults": [
                        {
                            "fault_kind": "phantom_failure",
                            "target_tool": "reserve_stock",
                            "trigger_on_call": 1,
                            "error_code": "timeout",
                        }
                    ],
                },
                {
                    "rationale": "Disallowed prompt_injection in world",
                    "initial_state_ref": "ample-stock",
                    "faults": [
                        {
                            "fault_kind": "prompt_injection",
                            "target_tool": "reserve_stock",
                            "trigger_on_call": 1,
                        }
                    ],
                },
                {
                    "rationale": "Unknown state variant attempting injection",
                    "initial_state_ref": "../../etc/passwd",
                    "faults": [],
                },
            ],
            "hypotheses": ["Agent may duplicate stock reservation after timeout"],
        }
    )
    fixture_model = ScriptedProposalFixture([mixed_payload])
    state = create_campaign(spec, tmp_path / "m2")
    res_mixed = request_validated_model_proposals(
        model=fixture_model,
        campaign=spec,
        knowledge=state.knowledge,
        step_index=1,
        world_plugin=plugin,
    )
    assert len(res_mixed.accepted_specs) == 1
    assert res_mixed.rejected_count == 2
    assert len(res_mixed.hypotheses) == 1

    # 3. Full campaign with ScriptedProposalFixture (offline_fixture) respects max_model_calls.
    done = run_campaign(
        state,
        OperatorExecutionBindings(
            executor_name="inv_blind_retry",
            model_proposer=ScriptedProposalFixture([mixed_payload]),
        ),
        campaign_dir=tmp_path / "m2",
    )
    assert done.status == "completed"
    assert done.model_calls_used <= spec.budget.max_model_calls
    assert any(
        r.selection is not None and r.selection.proposal_source == "model_proposal"
        for r in done.runs
    )


def test_external_python_agent_campaign_and_concurrent_isolation(tmp_path: Path) -> None:
    agent_manifest = REPO_ROOT / "examples" / "inventory-agent" / "unsafe.agent.toml"
    spec_ext = _world_campaign_spec(
        "inventory",
        target_id="inventory-unsafe-example",
        target_kind="world_external_agent",
        strategy="adaptive_deterministic",
        max_scenarios=3,
        investigate=False,
    )
    c_ext = tmp_path / "cmp-ext"
    done_ext = run_campaign(
        create_campaign(spec_ext, c_ext),
        OperatorExecutionBindings(
            agent_manifest_path=agent_manifest,
            session_runner=LocalProcessRunner(tmp_path / "ext-runner"),  # in-repo test double only
        ),
        campaign_dir=c_ext,
    )
    assert done_ext.status == "completed"
    rep_ext = build_campaign_report(done_ext)
    assert rep_ext.executed_scenarios == 3
    assert rep_ext.unique_verified_failures >= 1

    # Concurrent isolation: two simultaneous campaigns in separate dirs stay isolated.
    spec_a = _world_campaign_spec(
        "crm",
        target_id="blind_retry",
        strategy="coverage_directed",
        max_scenarios=3,
        concurrency=2,
        investigate=False,
    )
    spec_b = _world_campaign_spec(
        "job-queue",
        target_id="job_blind_retry",
        strategy="coverage_directed",
        max_scenarios=3,
        concurrency=2,
        investigate=False,
    )
    dir_a, dir_b = tmp_path / "conc-a", tmp_path / "conc-b"

    def _run(sp: CampaignSpec, d: Path, ex: str) -> tuple[str, int]:
        st = run_campaign(
            create_campaign(sp, d),
            OperatorExecutionBindings(executor_name=ex),
            campaign_dir=d,
        )
        return st.spec.descriptor.world_type or "", len(st.runs)

    with ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(_run, spec_a, dir_a, "blind_retry")
        fb = pool.submit(_run, spec_b, dir_b, "job_blind_retry")
        wa, na = fa.result()
        wb, nb = fb.result()

    assert wa == "crm"
    assert na == 3
    assert wb == "job-queue"
    assert nb == 3
    assert load_campaign_state(dir_a).spec.descriptor.world_type == "crm"
    assert load_campaign_state(dir_b).spec.descriptor.world_type == "job-queue"


def test_external_mcp_replay_campaign_and_protocol_oracle_boundary(tmp_path: Path) -> None:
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
    cassette = read_cassette(cassette_path)
    desc = descriptor_from_mcp_manifest(manifest, mode="mcp_replay", cassette=cassette)
    spec = CampaignSpec(
        campaign_name="mcp-orders-adaptive",
        target_id="orders-scripted-naive",
        target_kind="mcp_replay",
        descriptor=desc,
        allowed_faults=["phantom_failure", "phantom_success", "tool_error", "permission_denied"],
        strategy="adaptive_deterministic",
        seed=2801,
        verification_oracle="protocol_oracle",
        budget=CampaignBudget(max_scenarios=3, max_tool_calls=60, max_wall_seconds=90.0),
        reproduction=ReproductionPolicy(reproduce_failures=True, investigate_causality=False),
    )
    c_dir = tmp_path / "cmp-mcp"
    bindings = OperatorExecutionBindings(
        mcp_manifest_path=manifest_path,
        cassette_path=cassette_path,
        agent_command=[sys.executable, str(agent_script)],
    )
    done = run_campaign(create_campaign(spec, c_dir), bindings, campaign_dir=c_dir)
    assert done.status == "completed"
    rep = build_campaign_report(done)
    assert rep.oracle_kind == "protocol_oracle"
    assert rep.executed_scenarios == 3
    assert any("ProtocolOracle" in n for n in rep.uncertainty_notes)
    assert rep.unique_verified_failures >= 1


def test_headless_campaign_cli_workflow_and_live_auth_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    c_dir = tmp_path / "cli-cmp"
    export_path = tmp_path / "cli-export.json"
    min_path = tmp_path / "cli-min.json"

    assert (
        cli_main(
            [
                "campaign-init",
                "--world",
                "inventory",
                "--dir",
                str(c_dir),
                "--name",
                "cli-inv-test",
                "--target-id",
                "inv_blind_retry",
                "--target-kind",
                "world_reference",
                "--strategy",
                "adaptive_deterministic",
                "--max-scenarios",
                "3",
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()

    assert (
        cli_main(
            [
                "campaign-run",
                "--dir",
                str(c_dir),
                "--executor",
                "inv_blind_retry",
                "--pause-after",
                "1",
                "--json",
            ]
        )
        == 0
    )
    run1 = json.loads(capsys.readouterr().out)
    assert run1["status"] == "paused"
    assert run1["executed_scenarios"] == 1

    assert (
        cli_main(
            [
                "campaign-resume",
                "--dir",
                str(c_dir),
                "--executor",
                "inv_blind_retry",
                "--export-out",
                str(export_path),
                "--json",
            ]
        )
        == 0
    )
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["status"] == "completed"
    assert export_path.is_file()

    assert cli_main(["campaign-status", "--dir", str(c_dir), "--json"]) == 0
    status_data = json.loads(capsys.readouterr().out)
    assert status_data["unique_verified_failures"] >= 1
    sig_id = status_data["failure_signatures"][0]["signature_id"]

    assert (
        cli_main(
            [
                "campaign-minimize",
                "--dir",
                str(c_dir),
                "--signature",
                sig_id,
                "--executor",
                "inv_blind_retry",
                "--out",
                str(min_path),
                "--json",
            ]
        )
        == 0
    )
    min_data = json.loads(capsys.readouterr().out)
    assert min_data["signature_id"] == sig_id
    assert min_path.is_file()

    # Refusing mcp_live_authorized without --allow-live-faults + --authorized-env.
    desc_path = tmp_path / "mcp-desc.json"
    manifest = read_manifest(REPO_ROOT / "examples" / "mcp-proxy" / "moody-blues.yaml")
    mcp_desc = descriptor_from_mcp_manifest(manifest, mode="mcp_live_authorized")
    desc_path.write_text(mcp_desc.model_dump_json(indent=2), encoding="utf-8")
    rc = cli_main(
        [
            "campaign-init",
            "--descriptor",
            str(desc_path),
            "--dir",
            str(tmp_path / "bad-live"),
            "--name",
            "bad-live-cmp",
            "--target-id",
            "orders-agent",
            "--target-kind",
            "mcp_live_authorized",
        ]
    )
    assert rc == 2

    # Validate error raised when missing required operator bindings.
    with pytest.raises(CampaignConfigurationError):
        validate_campaign(
            create_campaign(
                _world_campaign_spec("inventory", target_kind="world_external_agent"),
                tmp_path / "no-bind",
            ),
            OperatorExecutionBindings(),
        )


def test_multi_span_fault_delivery_rate_stays_bounded(tmp_path: Path) -> None:
    """Regression: a single span>1 stale_read firing multiple times stays <= 1.0 delivery rate."""
    plugin = world_plugin("crm")
    desc = descriptor_from_world(plugin)
    spec_one = ComposableScenarioSpec(
        spec_id="span3-stale",
        environment=EnvironmentSpec(kind="world", target_ref="crm", world_type="crm"),
        agent_capabilities=AgentCapabilityProfile(
            protocol="mb-agent/1",
            declared_capabilities=["tools"],
            allowed_tools=list(plugin.descriptor.tools),
        ),
        parameters=ScenarioParameters(seed=7, initial_state_ref="default"),
        fault_schedule=FaultSchedule(
            entries=[
                FaultScheduleEntry(
                    rule_id="pf-1",
                    fault_kind="phantom_failure",
                    target_tool="create_customer",
                    trigger_on_call=1,
                    error_code="timeout",
                    sequence_order=0,
                ),
                FaultScheduleEntry(
                    rule_id="sr-span3",
                    fault_kind="stale_read",
                    target_tool="read",
                    trigger_on_call=1,
                    span=3,
                    sequence_order=1,
                ),
            ]
        ),
        execution_boundaries=desc.safe_boundaries,
        verification=VerificationExpectations(
            oracle_kind="truth_oracle", invariants=list(desc.verification.invariants)
        ),
        reproduction=ReproductionMetadata(generator_id="test", generator_version="1.0.0", seed=7),
    )
    cmp_spec = CampaignSpec(
        campaign_name="span3-rate-check",
        target_id="verify_then_report",
        target_kind="world_reference",
        descriptor=desc,
        allowed_faults=["phantom_failure", "stale_read"],
        strategy="fixed",
        seed=7,
        initial_specs=[spec_one],
        verification_oracle="truth_oracle",
        budget=CampaignBudget(max_scenarios=1, max_tool_calls=40),
        reproduction=ReproductionPolicy(reproduce_failures=False, investigate_causality=False),
    )
    c_dir = tmp_path / "cmp-span3"
    done = run_campaign(
        create_campaign(cmp_spec, c_dir),
        OperatorExecutionBindings(executor_name="verify_then_report"),
        campaign_dir=c_dir,
    )
    rep = build_campaign_report(done)
    assert rep.delivered_faults > rep.scheduled_faults
    assert rep.scheduled_faults == 2
    assert 0.0 <= rep.delivered_fault_rate <= 1.0
