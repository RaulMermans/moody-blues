"""Campaign orchestration, lifecycle persistence, recovery, reporting, and portable export.

Reuses the existing World Engine, ExternalAgentTarget, MCP proxy runner, TruthOracle, and
ProtocolOracle without introducing any parallel execution engine, proxy, or Oracle.

Security & operational guarantees:
- Execution bindings (external agent manifests, MCP cassettes, live targets, subprocess commands)
  are supplied exclusively by the operator at runtime via ``OperatorExecutionBindings``, never
  loaded automatically from imported evidence or persisted JSON.
- Every completed run's evidence and updated ``CampaignState`` are persisted atomically before
  the next scenario is scheduled.
- Safe cancellation and interruption leave unfinished scenarios explicitly marked ``interrupted``
  and never silently repeat live state-changing operations.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any

from moody_blues.campaigns.adaptive import (
    generate_candidate_pool,
    select_next_candidate,
    update_knowledge,
)
from moody_blues.campaigns.investigation import (
    ProbeOutcome,
    investigate_failure,
    minimize_failure,
)
from moody_blues.campaigns.model_proposer import (
    ProposalModelPort,
    request_validated_model_proposals,
)
from moody_blues.campaigns.signatures import (
    build_failure_signature,
    classify_failure,
)
from moody_blues.contracts.campaigns import (
    CampaignEvidenceExport,
    CampaignKnowledgeState,
    CampaignReport,
    CampaignRunRecord,
    CampaignSpec,
    CampaignState,
    CampaignStatus,
    CausalAttributionReport,
    FailureSignature,
    MinimizationReport,
    SelectionDecision,
    SelectionScoreBreakdown,
)
from moody_blues.contracts.mcp_proxy import WorkflowManifest
from moody_blues.contracts.oracle import Verdict
from moody_blues.contracts.scenario_composition import (
    AgentCapabilityProfile,
    ComposableScenarioSpec,
    EnvironmentSpec,
)
from moody_blues.external.bundle import AgentBundle, build_bundle
from moody_blues.mcp_proxy.compiler import read_manifest
from moody_blues.mcp_proxy.redaction import redact_object
from moody_blues.sandbox.session import SessionRunner
from moody_blues.scenarios.coverage import (
    ScenarioCoverageTracker,
    combination_label,
    semantic_key,
)
from moody_blues.scenarios.generator import GeneratorConfig, generate_scenarios
from moody_blues.scenarios.mcp_runner import (
    GeneratedMcpRunEvidence,
    McpSubprocessError,
    execute_mcp_spec,
)
from moody_blues.scenarios.validator import ScenarioValidationError, validate_scenario_spec
from moody_blues.scenarios.world_adapter import (
    GeneratedRunEvidence,
    execute_external_world_spec,
    execute_world_spec,
)
from moody_blues.world.plugin import WorldPlugin
from moody_blues.world.registry import world_plugin as resolve_world_plugin


class CampaignConfigurationError(ValueError):
    """Raised when a campaign spec or operator execution binding fails validation."""


@dataclass(frozen=True, slots=True)
class OperatorExecutionBindings:
    """Trusted operator-supplied runtime bindings (strictly separate from declarative state)."""

    executor_name: str | None = None
    agent_manifest_path: Path | None = None
    session_runner: SessionRunner | None = None
    mcp_manifest_path: Path | None = None
    cassette_path: Path | None = None
    live_target: str | None = None
    agent_command: Sequence[str] = ()
    allow_env: Sequence[str] = ()
    model_proposer: ProposalModelPort | None = None
    pause_after_runs: int | None = None
    extra_tags: dict[str, str] = field(default_factory=dict[str, str])


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _campaign_id_for(spec: CampaignSpec) -> str:
    return "cmp_" + spec.canonical_sha256()[:16]


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_campaign_state(campaign_dir: Path) -> CampaignState:
    state_path = campaign_dir / "state.json"
    if not state_path.is_file():
        raise FileNotFoundError(f"campaign state not found: {state_path}")
    return CampaignState.model_validate_json(state_path.read_text(encoding="utf-8"))


def save_campaign_state(campaign_dir: Path, state: CampaignState) -> Path:
    state_path = campaign_dir / "state.json"
    _atomic_write_json(state_path, state.model_dump(mode="json"))
    return state_path


def _resolve_world_and_manifest(
    spec: CampaignSpec, bindings: OperatorExecutionBindings
) -> tuple[WorldPlugin | None, WorkflowManifest | None, AgentBundle | None]:
    plugin: WorldPlugin | None = None
    manifest: WorkflowManifest | None = None
    bundle: AgentBundle | None = None

    if spec.target_kind in ("world_reference", "world_external_agent"):
        if spec.descriptor.world_type is None:
            raise CampaignConfigurationError("world campaign descriptor missing world_type")
        plugin = resolve_world_plugin(spec.descriptor.world_type)
        if spec.target_kind == "world_reference":
            exec_name = bindings.executor_name or spec.target_id
            available_executors = plugin.executors()
            if exec_name not in available_executors:
                raise CampaignConfigurationError(
                    f"unknown reference executor {exec_name!r} for world "
                    f"{spec.descriptor.world_type!r}; available: {sorted(available_executors)}"
                )
        else:
            if bindings.agent_manifest_path is None:
                raise CampaignConfigurationError(
                    "world_external_agent campaign requires operator agent_manifest_path"
                )
            if bindings.session_runner is None:
                raise CampaignConfigurationError(
                    "world_external_agent campaign requires a SessionRunner (Docker sandbox)"
                )
            bundle = build_bundle(bindings.agent_manifest_path)
    else:
        if bindings.mcp_manifest_path is None:
            raise CampaignConfigurationError("MCP campaign requires operator mcp_manifest_path")
        if not bindings.agent_command:
            raise CampaignConfigurationError("MCP campaign requires operator agent_command")
        manifest = read_manifest(bindings.mcp_manifest_path)
        if spec.target_kind == "mcp_replay":
            if bindings.cassette_path is None:
                raise CampaignConfigurationError("mcp_replay campaign requires cassette_path")
            if bindings.live_target is not None:
                raise CampaignConfigurationError("mcp_replay refuses live_target")
        else:
            if bindings.live_target is None:
                raise CampaignConfigurationError("mcp_live_authorized requires live_target")
            if not spec.allow_live_faults or not spec.authorized_env:
                raise CampaignConfigurationError(
                    "mcp_live_authorized requires allow_live_faults=True and authorized_env"
                )

    if spec.strategy == "model_assisted" and bindings.model_proposer is None:
        raise CampaignConfigurationError(
            "model_assisted strategy requires an explicit ProposalModelPort binding"
        )
    return plugin, manifest, bundle


def create_campaign(spec: CampaignSpec, campaign_dir: Path) -> CampaignState:
    """Create and persist a new campaign in ``created`` state."""
    campaign_dir.mkdir(parents=True, exist_ok=True)
    (campaign_dir / "runs").mkdir(parents=True, exist_ok=True)
    now = _utc_now()
    state = CampaignState(
        campaign_id=_campaign_id_for(spec),
        status="created",
        created_at_utc=now,
        updated_at_utc=now,
        spec=spec,
    )
    save_campaign_state(campaign_dir, state)
    return state


def validate_campaign(
    state: CampaignState,
    bindings: OperatorExecutionBindings,
    *,
    campaign_dir: Path | None = None,
) -> CampaignState:
    """Validate campaign contracts, initial specs, and operator bindings before execution."""
    plugin, manifest, _bundle = _resolve_world_and_manifest(state.spec, bindings)
    for idx, initial in enumerate(state.spec.initial_specs):
        report = validate_scenario_spec(
            initial,
            manifest=manifest,
            world_plugin=plugin,
            descriptor=state.spec.descriptor,
        )
        if not report.valid:
            codes = ", ".join(issue.code for issue in report.issues)
            raise CampaignConfigurationError(
                f"initial_specs[{idx}] ({initial.spec_id}) failed validation: {codes}"
            )
    updated = state.model_copy(update={"status": "validated", "updated_at_utc": _utc_now()})
    if campaign_dir is not None:
        save_campaign_state(campaign_dir, updated)
    return updated


def _execute_one_spec(
    scenario_spec: ComposableScenarioSpec,
    *,
    campaign: CampaignSpec,
    bindings: OperatorExecutionBindings,
    bundle: AgentBundle | None,
    evidence_path_hint: str,
    cancel: threading.Event | None,
) -> tuple[GeneratedRunEvidence | GeneratedMcpRunEvidence, list[str], list[str], list[str], bool]:
    """Execute one scenario via the existing trusted world, external-agent, or MCP runner.

    Returns ``(evidence, tool_sequence, violated_rules, evaluated_rules, replay_downgraded)``.
    """
    if campaign.target_kind == "world_reference":
        exec_name = bindings.executor_name or campaign.target_id
        ev, report = execute_world_spec(
            scenario_spec,
            exec_name,
            evidence_path_hint=evidence_path_hint,
        )
        tool_seq = [t.tool for t in report.tool_trace]
        violated = [str(i) for i in report.oracle.invariants_violated]
        evaluated = list(scenario_spec.verification.invariants) or violated
        return ev, tool_seq, violated, evaluated, False

    if campaign.target_kind == "world_external_agent":
        if bindings.agent_manifest_path is None or bindings.session_runner is None:
            raise CampaignConfigurationError(
                "world_external_agent execution requires agent_manifest_path and session_runner"
            )
        ev, result = execute_external_world_spec(
            scenario_spec,
            bindings.agent_manifest_path,
            runner=bindings.session_runner,
            evidence_path_hint=evidence_path_hint,
            bundle=bundle,
        )
        tool_seq = [t.tool for t in result.world_trace]
        violated = [str(i) for i in result.oracle.invariants_violated]
        evaluated = list(scenario_spec.verification.invariants) or violated
        return ev, tool_seq, violated, evaluated, False

    if bindings.mcp_manifest_path is None:
        raise CampaignConfigurationError("MCP execution requires mcp_manifest_path")
    mcp_ev, _proxy_bundle = execute_mcp_spec(
        scenario_spec,
        manifest_path=bindings.mcp_manifest_path,
        agent_command=bindings.agent_command,
        cassette_path=bindings.cassette_path,
        live_target=bindings.live_target,
        allow_live_faults=campaign.allow_live_faults,
        authorized_env=campaign.authorized_env,
        allow_env=bindings.allow_env,
        evidence_path_hint=evidence_path_hint,
        cancel=cancel,
    )
    proto = mcp_ev.protocol_report
    violated = [k.value for k, v in proto.checks.items() if v.value == "violated"]
    evaluated = [k.value for k, v in proto.checks.items() if v.value != "undetermined"]
    tool_seq = sorted(proto.faults_delivered.keys()) if proto.faults_delivered else []
    replay_downgraded = any(
        "replay" in note.lower() or "undetermined" in note.lower()
        for note in mcp_ev.uncertainty_notes
    )
    return mcp_ev, tool_seq, violated, evaluated, replay_downgraded


def _build_static_queue(
    campaign: CampaignSpec,
    *,
    world_plugin: WorldPlugin | None,
    manifest: WorkflowManifest | None,
) -> list[tuple[ComposableScenarioSpec, str, str]]:
    """Build deterministic initial queue for non-adaptive campaign strategies."""
    if campaign.strategy == "fixed" and campaign.initial_specs:
        return [
            (s, "initial_suite", f"fixed initial scenario {s.spec_id}")
            for s in campaign.initial_specs[: campaign.budget.max_scenarios]
        ]
    # Fallback to deterministic single-fault baseline if no initial_specs were provided.
    descriptor = campaign.descriptor
    env_spec = EnvironmentSpec(
        kind=descriptor.kind,
        target_ref=descriptor.target_ref,
        world_type=descriptor.world_type,
        replay_cassette_sha256=descriptor.replay_cassette_sha256,
        requires_explicit_live_authorization=descriptor.requires_explicit_live_authorization,
    )
    agent_caps = AgentCapabilityProfile(
        protocol=descriptor.protocol,
        declared_capabilities=["tools"],
        allowed_tools=[op.name for op in descriptor.operations],
    )
    gen_strategy = (
        "randomized"
        if campaign.strategy == "randomized"
        else (
            "combinatorial"
            if campaign.strategy in ("combinatorial", "fixed")
            else "coverage_directed"
        )
    )
    suite = generate_scenarios(
        GeneratorConfig(
            environment=env_spec,
            agent_capabilities=agent_caps,
            permitted_faults=list(campaign.allowed_faults),
            execution_boundaries=descriptor.safe_boundaries,
            seed=campaign.seed,
            max_scenarios=campaign.budget.max_scenarios,
            max_complexity=1 if campaign.strategy == "fixed" else campaign.budget.max_complexity,
            strategy=gen_strategy,  # type: ignore[arg-type]
            trace_aware=(campaign.strategy == "trace_aware" or bool(descriptor.observed_traces)),
        ),
        descriptor=descriptor,
        manifest=manifest,
        world_plugin=world_plugin,
    )
    return [
        (s, "deterministic", f"{campaign.strategy} candidate {s.spec_id}")
        for s in suite.specs[: campaign.budget.max_scenarios]
    ]


def _rebuild_tracker(state: CampaignState) -> ScenarioCoverageTracker:
    tracker = ScenarioCoverageTracker(
        universe_operations=[op.name for op in state.spec.descriptor.operations],
        universe_fault_kinds=list(state.spec.allowed_faults),
    )
    for run in state.runs:
        tracker.record_spec(run.spec)
        if run.status == "completed":
            tracker.record_execution(
                scheduled_faults=run.scheduled_faults,
                delivered_faults=run.delivered_faults,
                executed_operations=run.executed_operations,
                delivered_fault_kinds=run.delivered_fault_kinds,
                verified_rules=run.invariants_or_checks_evaluated,
            )
    return tracker


def recover_campaign(campaign_dir: Path) -> CampaignState:
    """Safely recover a campaign that crashed or was interrupted mid-run.

    Marks any in-flight scenario explicitly as ``interrupted`` without silently re-executing it,
    and transitions the campaign to ``interrupted`` ready for operator inspection or resume.
    """
    state = load_campaign_state(campaign_dir)
    inflight_path = campaign_dir / "inflight.json"
    runs = list(state.runs)
    changed = False

    if inflight_path.is_file():
        raw = json.loads(inflight_path.read_text(encoding="utf-8"))
        spec = ComposableScenarioSpec.model_validate(raw["spec"])
        run_index = int(raw["run_index"])
        run_id = str(raw["run_id"])
        if not any(r.run_id == run_id for r in runs):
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
                    scheduled_fault_rules=[e.rule_id for e in spec.fault_schedule.entries],
                    fault_combination=combination_label(spec),
                    tool_calls=0,
                    duration_ms=0.0,
                    failure_classification="infrastructure_failure",
                    error_message=(
                        "Scenario was in flight when campaign stopped; not silently repeated."
                    ),
                    spec=spec,
                )
            )
        inflight_path.unlink(missing_ok=True)
        changed = True

    if state.status == "running" or changed:
        state = state.model_copy(
            update={
                "status": "interrupted",
                "runs": runs,
                "updated_at_utc": _utc_now(),
                "stop_reason": state.stop_reason or "recovered_after_interruption",
            }
        )
        save_campaign_state(campaign_dir, state)
    return state


def _select_step_scenario(
    *,
    campaign: CampaignSpec,
    step_index: int,
    is_adaptive: bool,
    static_queue: list[tuple[ComposableScenarioSpec, str, str]],
    knowledge: CampaignKnowledgeState,
    tracker: ScenarioCoverageTracker,
    executed_keys: set[str],
    plugin: WorldPlugin | None,
    manifest: WorkflowManifest | None,
    proposer: ProposalModelPort | None,
    model_calls_used: int,
) -> tuple[ComposableScenarioSpec | None, SelectionDecision | None, CampaignKnowledgeState, int]:
    """Choose the next scenario and return updated knowledge and model call count."""
    if static_queue:
        cand_spec, src, rsn = static_queue.pop(0)
        if campaign.strategy == "trace_aware" and knowledge.observed_traces and step_index > 1:
            updated_desc = campaign.descriptor.model_copy(
                update={"observed_traces": knowledge.observed_traces[-12:]}
            )
            refreshed = _build_static_queue(
                campaign.model_copy(update={"descriptor": updated_desc}),
                world_plugin=plugin,
                manifest=manifest,
            )
            fresh_unseen = [
                item for item in refreshed if semantic_key(item[0]) not in executed_keys
            ]
            if fresh_unseen:
                cand_spec, src, rsn = fresh_unseen[0]
                static_queue[:] = fresh_unseen[1:]
        decision = SelectionDecision(
            step_index=step_index,
            spec_id=cand_spec.spec_id,
            spec_sha256=cand_spec.canonical_sha256(),
            strategy=campaign.strategy,
            reason=rsn[:400],
            proposal_source="initial_suite" if src == "initial_suite" else "deterministic",
            scores=SelectionScoreBreakdown(),
        )
        return cand_spec, decision, knowledge, model_calls_used

    if not is_adaptive:
        return None, None, knowledge, model_calls_used

    raw_pool = generate_candidate_pool(
        campaign,
        knowledge,
        step_index=step_index,
        world_plugin=plugin,
        manifest=manifest,
    )
    candidates: list[tuple[ComposableScenarioSpec, str | None, str, str]] = [
        (sp, trig, rsn, "deterministic") for sp, trig, rsn in raw_pool
    ]
    if (
        campaign.strategy == "model_assisted"
        and proposer is not None
        and model_calls_used < campaign.budget.max_model_calls
    ):
        model_calls_used += 1
        prop_res = request_validated_model_proposals(
            model=proposer,
            campaign=campaign,
            knowledge=knowledge,
            step_index=step_index,
            world_plugin=plugin,
            manifest=manifest,
        )
        for p_spec, p_reason in zip(
            prop_res.accepted_specs, prop_res.accepted_reasons, strict=True
        ):
            candidates.append((p_spec, None, p_reason, "model_proposal"))
        if prop_res.hypotheses:
            knowledge = knowledge.model_copy(
                update={
                    "unresolved_hypotheses": [
                        *knowledge.unresolved_hypotheses,
                        *prop_res.hypotheses,
                    ][-32:]
                }
            )
    picked = select_next_candidate(
        candidates,
        step_index=step_index,
        strategy=campaign.strategy,
        tracker=tracker,
        knowledge=knowledge,
        executed_keys=executed_keys,
        world_plugin=plugin,
    )
    if picked is None:
        return None, None, knowledge, model_calls_used
    return picked[0], picked[1], knowledge, model_calls_used


def _run_failure_followups(
    *,
    campaign: CampaignSpec,
    sig: FailureSignature,
    next_spec: ComposableScenarioSpec,
    run_id: str,
    probe: Any,
    plugin: WorldPlugin | None,
    manifest: WorkflowManifest | None,
    knowledge: CampaignKnowledgeState,
    total_tool_calls: int,
) -> tuple[
    FailureSignature,
    CampaignKnowledgeState,
    list[CausalAttributionReport],
    list[MinimizationReport],
    int,
]:
    """Execute bounded reproduction, causal attribution, and optional minimization."""
    new_attrs: list[CausalAttributionReport] = []
    new_mins: list[MinimizationReport] = []

    if campaign.reproduction.investigate_causality:
        attr, extra_calls = investigate_failure(
            signature=sig,
            original_spec=next_spec,
            original_run_id=run_id,
            probe=probe,
            world_plugin=plugin,
            manifest=manifest,
        )
        total_tool_calls += extra_calls
        new_attrs.append(attr)
        sig = sig.model_copy(
            update={"classification": attr.classification, "reproduced": attr.reproduced}
        )
        repro_map = dict(knowledge.reproduction_outcomes)
        repro_map[sig.signature_id] = attr.reproduced
        knowledge = knowledge.model_copy(update={"reproduction_outcomes": repro_map})
    elif campaign.reproduction.reproduce_failures:
        repro_out = probe(next_spec)
        total_tool_calls += repro_out.tool_calls
        repro_ok = repro_out.verdict is Verdict.VIOLATION
        sig = sig.model_copy(update={"reproduced": repro_ok})
        repro_map = dict(knowledge.reproduction_outcomes)
        repro_map[sig.signature_id] = repro_ok
        knowledge = knowledge.model_copy(update={"reproduction_outcomes": repro_map})

    if (
        campaign.reproduction.minimize_failures
        and sig.reproduced is not False
        and total_tool_calls < campaign.budget.max_tool_calls
    ):
        min_rep, min_calls = minimize_failure(
            signature=sig,
            original_spec=next_spec,
            original_run_id=run_id,
            probe=probe,
            max_attempts=campaign.reproduction.max_minimization_attempts,
            world_plugin=plugin,
            manifest=manifest,
        )
        total_tool_calls += min_calls
        new_mins.append(min_rep)
        if min_rep.reduction_achieved:
            sig = sig.model_copy(update={"minimized_spec_sha256": min_rep.minimized_spec_sha256})

    return sig, knowledge, new_attrs, new_mins, total_tool_calls


def _run_parallel_batch(
    *,
    state: CampaignState,
    campaign: CampaignSpec,
    bindings: OperatorExecutionBindings,
    bundle: AgentBundle | None,
    campaign_dir: Path,
    runs_dir: Path,
    batch: Sequence[tuple[ComposableScenarioSpec, str, str]],
    tracker: ScenarioCoverageTracker,
    executed_keys: set[str],
    started_mono: float,
    cancel: threading.Event | None,
) -> CampaignState:
    """Execute a bounded parallel batch for non-adaptive world reference campaigns."""
    runs = list(state.runs)
    knowledge = state.knowledge
    total_tool_calls = state.total_tool_calls
    base_elapsed = state.elapsed_seconds
    final_status: CampaignStatus = "completed"
    stop_reason: str | None = "completed_plan"

    def _exec_worker(
        item: tuple[int, ComposableScenarioSpec, str, str],
    ) -> tuple[
        int,
        ComposableScenarioSpec,
        str,
        str,
        GeneratedRunEvidence | GeneratedMcpRunEvidence,
        list[str],
        list[str],
        list[str],
        bool,
    ]:
        idx, sp, src, rsn = item
        ev, seq, viol, evald, rd = _execute_one_spec(
            sp,
            campaign=campaign,
            bindings=bindings,
            bundle=bundle,
            evidence_path_hint=str(runs_dir / f"run_{idx:03d}.json"),
            cancel=cancel,
        )
        return idx, sp, src, rsn, ev, seq, viol, evald, rd

    indexed = [
        (len(runs) + offset + 1, sp, src, rsn) for offset, (sp, src, rsn) in enumerate(batch)
    ]
    with ThreadPoolExecutor(max_workers=campaign.budget.concurrency_limit) as pool:
        results = list(pool.map(_exec_worker, indexed))

    for run_idx, sp, src, rsn, ev, seq, viol, evald, rd in results:
        if total_tool_calls >= campaign.budget.max_tool_calls:
            final_status = "budget_exhausted"
            stop_reason = "max_tool_calls_reached"
            break
        run_id = f"run_{run_idx:03d}_{sp.canonical_sha256()[:8]}"
        ev_file = runs_dir / f"{run_id}.json"
        _atomic_write_json(ev_file, ev.model_dump(mode="json"))
        total_tool_calls += ev.tool_calls
        executed_keys.add(semantic_key(sp))
        tracker.record_spec(sp)
        deliv_kinds = (
            sorted({e.fault_kind for e in sp.fault_schedule.entries})
            if ev.delivered_faults > 0
            else []
        )
        tracker.record_execution(
            scheduled_faults=ev.scheduled_faults,
            delivered_faults=ev.delivered_faults,
            executed_operations=seq,
            delivered_fault_kinds=deliv_kinds,
            verified_rules=evald,
        )
        combo = combination_label(sp)
        fclass = (
            classify_failure(
                verdict=ev.verdict,
                status="completed",
                scheduled_faults=ev.scheduled_faults,
                delivered_faults=ev.delivered_faults,
                replay_downgraded=rd,
            )
            if ev.verdict is not Verdict.PASS
            else None
        )
        sig: FailureSignature | None = None
        if ev.verdict is Verdict.VIOLATION and fclass is not None:
            sig = build_failure_signature(
                target_id=campaign.target_id,
                environment_id=campaign.descriptor.environment_id,
                oracle_kind=campaign.verification_oracle,
                invariants_or_checks=viol,
                fault_combination=combo,
                classification=fclass,
                run_id=run_id,
            )
        sel = SelectionDecision(
            step_index=run_idx,
            spec_id=sp.spec_id,
            spec_sha256=sp.canonical_sha256(),
            strategy=campaign.strategy,
            reason=rsn[:400],
            proposal_source="initial_suite" if src == "initial_suite" else "deterministic",
            scores=SelectionScoreBreakdown(),
        )
        rec = CampaignRunRecord(
            run_index=run_idx,
            run_id=run_id,
            spec_id=sp.spec_id,
            spec_sha256=sp.canonical_sha256(),
            status="completed",
            verdict=ev.verdict,
            oracle_kind=campaign.verification_oracle,
            scheduled_faults=ev.scheduled_faults,
            delivered_faults=ev.delivered_faults,
            scheduled_fault_rules=[e.rule_id for e in sp.fault_schedule.entries],
            delivered_fault_kinds=deliv_kinds,
            executed_operations=sorted(set(seq)),
            invariants_or_checks_violated=viol,
            invariants_or_checks_evaluated=evald,
            fault_combination=combo,
            tool_calls=ev.tool_calls,
            duration_ms=ev.duration_ms,
            failure_signature_id=sig.signature_id if sig is not None else None,
            failure_classification=fclass,
            evidence_file=str(ev_file.relative_to(campaign_dir)),
            selection=sel,
            spec=sp,
        )
        runs.append(rec)
        knowledge = update_knowledge(knowledge, rec, tool_sequence=seq, signature=sig)
        state = state.model_copy(
            update={
                "status": "running",
                "updated_at_utc": _utc_now(),
                "runs": runs,
                "knowledge": knowledge,
                "total_tool_calls": total_tool_calls,
                "elapsed_seconds": round(base_elapsed + (perf_counter() - started_mono), 3),
            }
        )
        save_campaign_state(campaign_dir, state)

    state = state.model_copy(
        update={
            "status": final_status,
            "updated_at_utc": _utc_now(),
            "runs": runs,
            "knowledge": knowledge,
            "total_tool_calls": total_tool_calls,
            "elapsed_seconds": round(base_elapsed + (perf_counter() - started_mono), 3),
            "stop_reason": stop_reason,
        }
    )
    save_campaign_state(campaign_dir, state)
    return state


def run_campaign(
    state: CampaignState,
    bindings: OperatorExecutionBindings,
    *,
    campaign_dir: Path,
    cancel: threading.Event | None = None,
) -> CampaignState:
    """Execute (or resume) a validated campaign with checkpointed persistence and hard budgets."""
    if state.status in ("completed", "cancelled"):
        return state
    if state.status == "created":
        state = validate_campaign(state, bindings, campaign_dir=campaign_dir)
    else:
        _resolve_world_and_manifest(state.spec, bindings)

    plugin, manifest, bundle = _resolve_world_and_manifest(state.spec, bindings)
    campaign = state.spec
    runs_dir = campaign_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    inflight_path = campaign_dir / "inflight.json"

    # Recover any leftover inflight marker safely without silently repeating live calls.
    if inflight_path.is_file():
        state = recover_campaign(campaign_dir)

    state = state.model_copy(
        update={"status": "running", "updated_at_utc": _utc_now(), "stop_reason": None}
    )
    save_campaign_state(campaign_dir, state)

    tracker = _rebuild_tracker(state)
    executed_keys: set[str] = {semantic_key(r.spec) for r in state.runs}
    knowledge = state.knowledge
    runs = list(state.runs)
    attributions = list(state.attributions)
    minimizations = list(state.minimizations)
    total_tool_calls = state.total_tool_calls
    model_calls_used = state.model_calls_used
    base_elapsed = state.elapsed_seconds
    started_mono = perf_counter()

    def current_elapsed() -> float:
        return round(base_elapsed + (perf_counter() - started_mono), 3)

    # Initial queue for non-adaptive strategies or explicit initial_specs.
    is_adaptive = campaign.strategy in ("adaptive_deterministic", "model_assisted")
    raw_queue: list[tuple[ComposableScenarioSpec, str, str]] = (
        [
            (s, "initial_suite", f"Initial suite scenario {s.spec_id}")
            for s in campaign.initial_specs
        ]
        if is_adaptive
        else _build_static_queue(campaign, world_plugin=plugin, manifest=manifest)
    )
    static_queue: list[tuple[ComposableScenarioSpec, str, str]] = [
        item for item in raw_queue if semantic_key(item[0]) not in executed_keys
    ]

    runs_this_invocation = 0
    plateau_steps = 0
    _init_cov = tracker.report()
    last_cov_count = _init_cov.unique_scenarios + len(_init_cov.delivered_fault_kinds)
    final_status: CampaignStatus = "completed"
    stop_reason: str | None = "completed_plan"

    def _make_probe(base_run_id: str) -> Any:
        def _probe(cand_spec: ComposableScenarioSpec) -> ProbeOutcome:
            nonlocal total_tool_calls
            if total_tool_calls >= campaign.budget.max_tool_calls:
                return ProbeOutcome(
                    verdict=Verdict.INCONCLUSIVE,
                    delivered_faults=0,
                    invariants_or_checks_violated=[],
                    tool_calls=0,
                )
            try:
                ev, _seq, viol, _evald, _rd = _execute_one_spec(
                    cand_spec,
                    campaign=campaign,
                    bindings=bindings,
                    bundle=bundle,
                    evidence_path_hint=f"probe-{base_run_id}.json",
                    cancel=cancel,
                )
                return ProbeOutcome(
                    verdict=ev.verdict,
                    delivered_faults=ev.delivered_faults,
                    invariants_or_checks_violated=viol,
                    tool_calls=ev.tool_calls,
                )
            except (McpSubprocessError, ScenarioValidationError, ValueError):
                return ProbeOutcome(
                    verdict=Verdict.INCONCLUSIVE,
                    delivered_faults=0,
                    invariants_or_checks_violated=[],
                    tool_calls=0,
                )

        return _probe

    def _persist_checkpoint(
        status_now: CampaignStatus, reason_now: str | None = None
    ) -> CampaignState:
        nonlocal state
        state = state.model_copy(
            update={
                "status": status_now,
                "updated_at_utc": _utc_now(),
                "runs": runs,
                "knowledge": knowledge,
                "total_tool_calls": total_tool_calls,
                "elapsed_seconds": current_elapsed(),
                "model_calls_used": model_calls_used,
                "attributions": attributions,
                "minimizations": minimizations,
                "stop_reason": reason_now,
            }
        )
        save_campaign_state(campaign_dir, state)
        return state

    # Optional bounded parallel batch execution for non-adaptive world reference campaigns.
    use_parallel = (
        not is_adaptive
        and campaign.strategy != "trace_aware"
        and campaign.budget.concurrency_limit > 1
        and campaign.target_kind == "world_reference"
        and bindings.pause_after_runs is None
    )

    if use_parallel and static_queue:
        remaining_slots = max(0, campaign.budget.max_scenarios - len(runs))
        return _run_parallel_batch(
            state=state,
            campaign=campaign,
            bindings=bindings,
            bundle=bundle,
            campaign_dir=campaign_dir,
            runs_dir=runs_dir,
            batch=static_queue[:remaining_slots],
            tracker=tracker,
            executed_keys=executed_keys,
            started_mono=started_mono,
            cancel=cancel,
        )

    # Sequential checkpointed loop (adaptive, model-assisted, trace-aware, external, MCP).
    pause_after = bindings.pause_after_runs
    proposer = bindings.model_proposer
    while True:
        if cancel is not None and cancel.is_set():
            final_status = "cancelled"
            stop_reason = "operator_cancelled"
            break
        if pause_after is not None and runs_this_invocation >= pause_after:
            final_status = "paused"
            stop_reason = "operator_paused"
            break
        if len(runs) >= campaign.budget.max_scenarios:
            final_status = "completed"
            stop_reason = "max_scenarios_reached"
            break
        if total_tool_calls >= campaign.budget.max_tool_calls:
            final_status = "budget_exhausted"
            stop_reason = "max_tool_calls_reached"
            break
        if current_elapsed() >= campaign.budget.max_wall_seconds:
            final_status = "budget_exhausted"
            stop_reason = "max_wall_seconds_reached"
            break

        step_index = len(runs) + 1
        next_spec, decision, knowledge, model_calls_used = _select_step_scenario(
            campaign=campaign,
            step_index=step_index,
            is_adaptive=is_adaptive,
            static_queue=static_queue,
            knowledge=knowledge,
            tracker=tracker,
            executed_keys=executed_keys,
            plugin=plugin,
            manifest=manifest,
            proposer=proposer,
            model_calls_used=model_calls_used,
        )
        if next_spec is None or decision is None:
            final_status = "completed"
            stop_reason = "candidate_pool_exhausted"
            break

        run_id = f"run_{step_index:03d}_{next_spec.canonical_sha256()[:8]}"
        # Gate: validate every scenario immediately before execution.
        val = validate_scenario_spec(
            next_spec,
            manifest=manifest,
            world_plugin=plugin,
            descriptor=campaign.descriptor,
        )
        executed_keys.add(semantic_key(next_spec))
        if not val.valid:
            rec = CampaignRunRecord(
                run_index=step_index,
                run_id=run_id,
                spec_id=next_spec.spec_id,
                spec_sha256=next_spec.canonical_sha256(),
                status="invalid",
                verdict=None,
                oracle_kind=campaign.verification_oracle,
                scheduled_faults=len(next_spec.fault_schedule.entries),
                delivered_faults=0,
                scheduled_fault_rules=[e.rule_id for e in next_spec.fault_schedule.entries],
                fault_combination=combination_label(next_spec),
                tool_calls=0,
                duration_ms=0.0,
                failure_classification="invalid_scenario",
                selection=decision,
                error_message="; ".join(f"{i.code}: {i.message}" for i in val.issues),
                spec=next_spec,
            )
            runs.append(rec)
            runs_this_invocation += 1
            _persist_checkpoint("running")
            continue

        # Record inflight marker BEFORE executing so crash recovery knows not to silently repeat.
        _atomic_write_json(
            inflight_path,
            {"run_index": step_index, "run_id": run_id, "spec": next_spec.model_dump(mode="json")},
        )
        ev_file = runs_dir / f"{run_id}.json"
        try:
            ev, tool_seq, violated, evaluated, replay_downgraded = _execute_one_spec(
                next_spec,
                campaign=campaign,
                bindings=bindings,
                bundle=bundle,
                evidence_path_hint=str(ev_file),
                cancel=cancel,
            )
        except McpSubprocessError as exc:
            inflight_path.unlink(missing_ok=True)
            was_cancelled = cancel is not None and cancel.is_set()
            rec = CampaignRunRecord(
                run_index=step_index,
                run_id=run_id,
                spec_id=next_spec.spec_id,
                spec_sha256=next_spec.canonical_sha256(),
                status="interrupted" if was_cancelled else "failed",
                verdict=None,
                oracle_kind=campaign.verification_oracle,
                scheduled_faults=len(next_spec.fault_schedule.entries),
                delivered_faults=0,
                scheduled_fault_rules=[e.rule_id for e in next_spec.fault_schedule.entries],
                fault_combination=combination_label(next_spec),
                tool_calls=0,
                duration_ms=0.0,
                failure_classification="infrastructure_failure",
                selection=decision,
                error_message=str(exc),
                spec=next_spec,
            )
            runs.append(rec)
            runs_this_invocation += 1
            _persist_checkpoint("cancelled" if was_cancelled else "running")
            if was_cancelled:
                final_status = "cancelled"
                stop_reason = "operator_cancelled_during_run"
                break
            continue

        inflight_path.unlink(missing_ok=True)
        _atomic_write_json(ev_file, ev.model_dump(mode="json"))

        total_tool_calls += ev.tool_calls
        tracker.record_spec(next_spec)
        deliv_kinds = (
            sorted({e.fault_kind for e in next_spec.fault_schedule.entries})
            if ev.delivered_faults > 0
            else []
        )
        tracker.record_execution(
            scheduled_faults=ev.scheduled_faults,
            delivered_faults=ev.delivered_faults,
            executed_operations=tool_seq,
            delivered_fault_kinds=deliv_kinds,
            verified_rules=evaluated,
        )

        combo = combination_label(next_spec)
        fclass = (
            classify_failure(
                verdict=ev.verdict,
                status="completed",
                scheduled_faults=ev.scheduled_faults,
                delivered_faults=ev.delivered_faults,
                replay_downgraded=replay_downgraded,
            )
            if ev.verdict is not Verdict.PASS
            else None
        )
        sig: FailureSignature | None = None
        is_new_sig = False
        if ev.verdict is Verdict.VIOLATION and fclass is not None:
            sig = build_failure_signature(
                target_id=campaign.target_id,
                environment_id=campaign.descriptor.environment_id,
                oracle_kind=campaign.verification_oracle,
                invariants_or_checks=violated,
                fault_combination=combo,
                classification=fclass,
                run_id=run_id,
            )
            is_new_sig = sig.signature_id not in knowledge.verified_failure_signatures

        # Bounded causal attribution & optional minimization for newly seen failures.
        if (
            sig is not None
            and is_new_sig
            and campaign.target_kind != "mcp_live_authorized"
            and total_tool_calls < campaign.budget.max_tool_calls
        ):
            sig, knowledge, new_attrs, new_mins, total_tool_calls = _run_failure_followups(
                campaign=campaign,
                sig=sig,
                next_spec=next_spec,
                run_id=run_id,
                probe=_make_probe(run_id),
                plugin=plugin,
                manifest=manifest,
                knowledge=knowledge,
                total_tool_calls=total_tool_calls,
            )
            attributions.extend(new_attrs)
            minimizations.extend(new_mins)
            fclass = sig.classification

        rec = CampaignRunRecord(
            run_index=step_index,
            run_id=run_id,
            spec_id=next_spec.spec_id,
            spec_sha256=next_spec.canonical_sha256(),
            status="completed",
            verdict=ev.verdict,
            oracle_kind=campaign.verification_oracle,
            scheduled_faults=ev.scheduled_faults,
            delivered_faults=ev.delivered_faults,
            scheduled_fault_rules=[e.rule_id for e in next_spec.fault_schedule.entries],
            delivered_fault_kinds=(
                sorted({e.fault_kind for e in next_spec.fault_schedule.entries})
                if ev.delivered_faults > 0
                else []
            ),
            executed_operations=sorted(set(tool_seq)),
            invariants_or_checks_violated=violated,
            invariants_or_checks_evaluated=evaluated,
            fault_combination=combo,
            tool_calls=ev.tool_calls,
            duration_ms=ev.duration_ms,
            failure_signature_id=sig.signature_id if sig is not None else None,
            failure_classification=fclass,
            evidence_file=str(ev_file.relative_to(campaign_dir)),
            selection=decision,
            spec=next_spec,
        )
        runs.append(rec)
        runs_this_invocation += 1
        knowledge = update_knowledge(knowledge, rec, tool_sequence=tool_seq, signature=sig)
        _persist_checkpoint("running")

        # Evaluate early stopping conditions after persisting evidence.
        if (
            campaign.stopping.stop_on_first_critical
            and sig is not None
            and sig.severity == "critical"
        ):
            final_status = "completed"
            stop_reason = f"stop_on_first_critical:{sig.signature_id}"
            break
        if (
            campaign.stopping.stop_on_unique_failures is not None
            and len(knowledge.verified_failure_signatures)
            >= campaign.stopping.stop_on_unique_failures
        ):
            final_status = "completed"
            stop_reason = "stop_on_unique_failures_reached"
            break
        if campaign.stopping.stop_on_coverage_plateau_steps is not None:
            _cov_now = tracker.report()
            new_cov = _cov_now.unique_scenarios + len(_cov_now.delivered_fault_kinds)
            if new_cov > last_cov_count:
                last_cov_count = new_cov
                plateau_steps = 0
            else:
                plateau_steps += 1
            if plateau_steps >= campaign.stopping.stop_on_coverage_plateau_steps:
                final_status = "completed"
                stop_reason = "coverage_plateau_reached"
                break

    return _persist_checkpoint(final_status, stop_reason)


def resume_campaign(
    campaign_dir: Path,
    bindings: OperatorExecutionBindings,
    *,
    cancel: threading.Event | None = None,
) -> CampaignState:
    """Resume a paused or interrupted campaign from its last persisted checkpoint."""
    state = load_campaign_state(campaign_dir)
    if state.status == "running" or (campaign_dir / "inflight.json").is_file():
        state = recover_campaign(campaign_dir)
    if state.status not in ("paused", "interrupted", "validated", "created"):
        return state
    return run_campaign(state, bindings, campaign_dir=campaign_dir, cancel=cancel)


def minimize_campaign_failure(
    campaign_dir: Path,
    *,
    signature_id: str,
    bindings: OperatorExecutionBindings,
    max_attempts: int = 12,
) -> MinimizationReport:
    """Minimize one verified failure signature from a completed or paused campaign."""
    state = load_campaign_state(campaign_dir)
    plugin, manifest, bundle = _resolve_world_and_manifest(state.spec, bindings)
    sig = state.knowledge.verified_failure_signatures.get(signature_id)
    if sig is None:
        raise KeyError(
            f"failure signature {signature_id!r} not found in campaign {state.campaign_id}"
        )
    matching_runs = [r for r in state.runs if r.run_id == sig.first_seen_run_id]
    if not matching_runs:
        raise KeyError(f"original run {sig.first_seen_run_id!r} not found in campaign state")
    orig_run = matching_runs[0]

    def _probe(cand_spec: ComposableScenarioSpec) -> ProbeOutcome:
        ev, _seq, viol, _evald, _rd = _execute_one_spec(
            cand_spec,
            campaign=state.spec,
            bindings=bindings,
            bundle=bundle,
            evidence_path_hint="minimize-probe.json",
            cancel=None,
        )
        return ProbeOutcome(
            verdict=ev.verdict,
            delivered_faults=ev.delivered_faults,
            invariants_or_checks_violated=viol,
            tool_calls=ev.tool_calls,
        )

    report, extra_calls = minimize_failure(
        signature=sig,
        original_spec=orig_run.spec,
        original_run_id=orig_run.run_id,
        probe=_probe,
        max_attempts=max_attempts,
        world_plugin=plugin,
        manifest=manifest,
    )
    sigs = dict(state.knowledge.verified_failure_signatures)
    if report.reduction_achieved:
        sigs[signature_id] = sig.model_copy(
            update={"minimized_spec_sha256": report.minimized_spec_sha256}
        )
    updated = state.model_copy(
        update={
            "updated_at_utc": _utc_now(),
            "total_tool_calls": state.total_tool_calls + extra_calls,
            "knowledge": state.knowledge.model_copy(update={"verified_failure_signatures": sigs}),
            "minimizations": [*state.minimizations, report],
        }
    )
    save_campaign_state(campaign_dir, updated)
    return report


def build_campaign_report(state: CampaignState) -> CampaignReport:
    """Assemble a transparent campaign report without hiding missing evidence or untested gaps."""
    spec = state.spec
    desc = spec.descriptor

    executed = [r for r in state.runs if r.status == "completed"]
    invalid = [r for r in state.runs if r.status == "invalid"]
    interrupted = [r for r in state.runs if r.status in ("interrupted", "failed")]

    scheduled_total = sum(r.scheduled_faults for r in executed)
    delivered_events_total = sum(r.delivered_faults for r in executed)
    delivered_rules_total = sum(min(r.delivered_faults, r.scheduled_faults) for r in executed)
    delivered_rate = (
        round(delivered_rules_total / scheduled_total, 4) if scheduled_total > 0 else 1.0
    )

    declared_ops = {op.name for op in desc.operations}
    exercised_ops: set[str] = set()
    for r in executed:
        exercised_ops.update(r.executed_operations)
        for entry in r.spec.fault_schedule.entries:
            if entry.target_tool in declared_ops:
                exercised_ops.add(entry.target_tool)
    op_cov = round(len(exercised_ops & declared_ops) / max(1, len(declared_ops)), 4)

    allowed_faults = set(spec.allowed_faults)
    scheduled_fault_kinds: set[str] = set()
    delivered_fault_kinds: set[str] = set()
    for r in executed:
        for entry in r.spec.fault_schedule.entries:
            scheduled_fault_kinds.add(entry.fault_kind)
        delivered_fault_kinds.update(r.delivered_fault_kinds)
    fault_cov = round(len(scheduled_fault_kinds & allowed_faults) / max(1, len(allowed_faults)), 4)
    deliv_fault_cov = round(
        len(delivered_fault_kinds & allowed_faults) / max(1, len(allowed_faults)), 4
    )

    expected_rules = set(desc.verification.invariants) | set(desc.verification.protocol_checks)
    verified_rules: set[str] = set()
    for r in executed:
        verified_rules.update(r.invariants_or_checks_evaluated)
    verif_cov = (
        round(len(verified_rules & expected_rules) / len(expected_rules), 4)
        if expected_rules
        else 1.0
    )

    pass_n = sum(1 for r in executed if r.verdict is Verdict.PASS)
    viol_n = sum(1 for r in executed if r.verdict is Verdict.VIOLATION)
    inc_n = sum(1 for r in executed if r.verdict is Verdict.INCONCLUSIVE)

    sigs = list(state.knowledge.verified_failure_signatures.values())
    fault_induced_n = sum(1 for s in sigs if s.classification == "fault_induced")
    baseline_defect_n = sum(1 for s in sigs if s.classification == "agent_defect")

    repro_attempted = len(state.knowledge.reproduction_outcomes)
    repro_succeeded = sum(1 for ok in state.knowledge.reproduction_outcomes.values() if ok)
    repro_rate = round(repro_succeeded / repro_attempted, 4) if repro_attempted > 0 else None

    unexplored: list[str] = []
    for op in sorted(declared_ops - exercised_ops):
        unexplored.append(f"unexercised_operation:{op}")
    for fk in sorted(allowed_faults - delivered_fault_kinds):
        unexplored.append(f"undelivered_fault_kind:{fk}")
    for rule in sorted(expected_rules - verified_rules):
        unexplored.append(f"unverified_rule:{rule}")
    for trig in state.knowledge.undelivered_fault_triggers:
        unexplored.append(f"undelivered_trigger:{trig}")

    notes: list[str] = []
    if spec.verification_oracle == "protocol_oracle":
        notes.append(
            "ProtocolOracle evaluates observed MCP protocol interactions only, never authoritative "
            "external business state."
        )
    if scheduled_total > delivered_rules_total:
        notes.append(
            f"{scheduled_total - delivered_rules_total} of {scheduled_total} scheduled faults were "
            "never delivered and do not count as verified resilience against those failures."
        )
    if interrupted:
        notes.append(
            f"{len(interrupted)} scenario(s) were interrupted or failed infrastructure checks."
        )
    if inc_n > 0:
        notes.append(
            f"{inc_n} scenario(s) returned INCONCLUSIVE; insufficient evidence is not a PASS."
        )

    return CampaignReport(
        campaign_id=state.campaign_id,
        campaign_name=spec.campaign_name,
        status=state.status,
        strategy=spec.strategy,
        target_id=spec.target_id,
        target_kind=spec.target_kind,
        environment_id=desc.environment_id,
        oracle_kind=spec.verification_oracle,
        planned_scenarios=spec.budget.max_scenarios,
        executed_scenarios=len(executed),
        valid_scenarios=len(executed),
        invalid_scenarios=len(invalid),
        interrupted_scenarios=len(interrupted),
        scheduled_faults=scheduled_total,
        delivered_faults=delivered_events_total,
        delivered_fault_rate=delivered_rate,
        operation_coverage=op_cov,
        fault_mechanism_coverage=fault_cov,
        delivered_fault_coverage=deliv_fault_cov,
        combination_coverage=len(state.knowledge.tested_combinations),
        verification_coverage=verif_cov,
        pass_count=pass_n,
        violation_count=viol_n,
        inconclusive_count=inc_n,
        unique_verified_failures=len(sigs),
        fault_induced_failures=fault_induced_n,
        baseline_agent_defects=baseline_defect_n,
        reproduction_attempted=repro_attempted,
        reproduction_succeeded=repro_succeeded,
        reproduction_rate=repro_rate,
        minimized_failure_cases=sum(1 for m in state.minimizations if m.reduction_achieved),
        total_tool_calls=state.total_tool_calls,
        model_calls_used=state.model_calls_used,
        elapsed_seconds=state.elapsed_seconds,
        remaining_unexplored_conditions=unexplored,
        failure_signatures=sigs,
        uncertainty_notes=notes,
        stop_reason=state.stop_reason,
    )


def export_campaign_evidence(
    state: CampaignState,
    *,
    out_path: Path | None = None,
) -> CampaignEvidenceExport:
    """Export a portable, redacted campaign evidence bundle (contains zero raw cassettes)."""
    report = build_campaign_report(state)
    decisions = [r.selection for r in state.runs if r.selection is not None]
    bundle = CampaignEvidenceExport(
        exported_at_utc=_utc_now(),
        campaign_id=state.campaign_id,
        campaign_spec_sha256=state.spec.canonical_sha256(),
        report=report,
        selection_audit=decisions,
        attributions=list(state.attributions),
        minimizations=list(state.minimizations),
    )
    redacted_dict = redact_object(bundle.model_dump(mode="json"))
    sanitized = CampaignEvidenceExport.model_validate(redacted_dict)
    if out_path is not None:
        _atomic_write_json(out_path, sanitized.model_dump(mode="json"))
    return sanitized


def verify_campaign_export_integrity(bundle: CampaignEvidenceExport, spec: CampaignSpec) -> bool:
    """Verify that an exported campaign bundle matches its declared CampaignSpec fingerprint."""
    return (
        not bundle.contains_unredacted_payloads
        and bundle.campaign_spec_sha256 == spec.canonical_sha256()
        and bundle.campaign_id == _campaign_id_for(spec)
    )


def campaign_export_sha256(bundle: CampaignEvidenceExport) -> str:
    raw = json.dumps(
        bundle.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
