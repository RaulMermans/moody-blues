"""Campaign orchestration, transactional persistence, budget enforcement, and export.

Reuses the existing World Engine, ExternalAgentTarget, MCP proxy runner, TruthOracle, and
ProtocolOracle without introducing any parallel execution engine, proxy, or Oracle.

Sprint 29 guarantees:
- **Enforceable budgets (Section 3):** ``CampaignBudgetLedger`` reserves execution slots and
  exclusive tool-call slices BEFORE scheduling sequential, parallel, or follow-up executions,
  clamps each scenario's ``execution_boundaries`` to its reserved allowance, and NEVER silently
  discards an execution that already occurred.
- **Transactional persistence (Section 4):** ``TransactionalCampaignStore`` acquires an exclusive
  non-blocking ``fcntl.flock`` lock, persists hash-chained ``journal.jsonl`` entries with ``fsync``,
  commits ``runs/<run_id>.json`` and ``state.json`` BEFORE removing ``inflight/<run_id>.json``,
  and replays valid orphaned evidence cleanly during crash recovery.
- **Observed coverage accounting (Section 6):** Delivered fault rules, delivered fault kinds,
  individual delivery events, and executed operations come strictly from observed runtime traces
  and proxy ledgers—never inferred from planned fault schedules.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from moody_blues.campaigns.adaptive import (
    generate_candidate_pool,
    select_next_candidate,
    update_knowledge,
)
from moody_blues.campaigns.budget import (
    BudgetReservation,
    CampaignBudgetLedger,
    ExecutionKind,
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
from moody_blues.campaigns.store import (
    CampaignLockError,
    CrashHook,
    TransactionalCampaignStore,
    acquire_campaign_lock,
    durable_write_json,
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
    ExecutionIntentRecord,
    FailureSignature,
    MinimizationReport,
    SelectionDecision,
    SelectionScoreBreakdown,
    TrustModel,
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
    command_sha256,
    execute_mcp_spec,
)
from moody_blues.scenarios.validator import ScenarioValidationError, validate_scenario_spec
from moody_blues.scenarios.world_adapter import (
    GeneratedRunEvidence,
    execute_external_world_spec,
    execute_world_spec,
)
from moody_blues.world.plugin import WorldPlugin
from moody_blues.world.registry import config_sha256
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
    crash_hook: CrashHook | None = None
    extra_tags: dict[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True, slots=True)
class _ExecutionObservation:
    evidence: GeneratedRunEvidence | GeneratedMcpRunEvidence
    tool_sequence: list[str]
    executed_operations: list[str]
    delivered_fault_kinds: list[str]
    delivered_fault_rules: list[str]
    delivered_fault_events: int
    violated_rules: list[str]
    evaluated_rules: list[str]
    replay_downgraded: bool
    trust_model: TrustModel
    incomplete_observations: list[str]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _campaign_id_for(spec: CampaignSpec) -> str:
    return "cmp_" + spec.canonical_sha256()[:16]


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_campaign_state(campaign_dir: Path) -> CampaignState:
    return TransactionalCampaignStore(campaign_dir).load_state()


def save_campaign_state(campaign_dir: Path, state: CampaignState) -> Path:
    store = TransactionalCampaignStore(campaign_dir)
    return store.commit_checkpoint(state)


def _config_fingerprints(
    spec: CampaignSpec,
    bindings: OperatorExecutionBindings,
    plugin: WorldPlugin | None,
    bundle: AgentBundle | None,
) -> dict[str, str]:
    fps: dict[str, str] = {"campaign_spec_sha256": spec.canonical_sha256()}
    if plugin is not None:
        fps["world_config_sha256"] = config_sha256(plugin)
    if bundle is not None:
        fps["agent_manifest_sha256"] = bundle.manifest_sha256
        fps["agent_bundle_sha256"] = bundle.sha256
    if bindings.mcp_manifest_path is not None and bindings.mcp_manifest_path.is_file():
        fps["mcp_manifest_sha256"] = _file_sha256(bindings.mcp_manifest_path)
    if bindings.cassette_path is not None and bindings.cassette_path.is_file():
        fps["cassette_sha256"] = _file_sha256(bindings.cassette_path)
    if bindings.agent_command:
        fps["agent_command_sha256"] = command_sha256(bindings.agent_command)
    return fps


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
    """Create and durably persist a new campaign in ``created`` state."""
    store = TransactionalCampaignStore(campaign_dir)
    store.ensure_dirs()
    now = _utc_now()
    state = CampaignState(
        campaign_id=_campaign_id_for(spec),
        status="created",
        created_at_utc=now,
        updated_at_utc=now,
        spec=spec,
    )
    store.commit_checkpoint(state)
    return state


def validate_campaign(
    state: CampaignState,
    bindings: OperatorExecutionBindings,
    *,
    campaign_dir: Path | None = None,
) -> CampaignState:
    """Validate campaign contracts, initial specs, and operator bindings before execution."""
    plugin, manifest, bundle = _resolve_world_and_manifest(state.spec, bindings)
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
    updated = state.model_copy(
        update={
            "status": "validated",
            "updated_at_utc": _utc_now(),
            "execution_config_fingerprints": _config_fingerprints(
                state.spec, bindings, plugin, bundle
            ),
        }
    )
    if campaign_dir is not None:
        save_campaign_state(campaign_dir, updated)
    return updated


def _clamp_spec_boundaries(
    spec: ComposableScenarioSpec, reservation: BudgetReservation
) -> ComposableScenarioSpec:
    """Clamp scenario execution boundaries to the reservation's exclusive allowance."""
    bounded_tc = min(spec.execution_boundaries.max_tool_calls, reservation.tool_call_allowance)
    bounded_wall = min(
        spec.execution_boundaries.max_wall_seconds,
        max(1.0, reservation.wall_seconds_allowance),
    )
    return spec.model_copy(
        update={
            "execution_boundaries": spec.execution_boundaries.model_copy(
                update={"max_tool_calls": max(1, bounded_tc), "max_wall_seconds": bounded_wall}
            )
        }
    )


def _execute_one_spec(
    scenario_spec: ComposableScenarioSpec,
    *,
    campaign: CampaignSpec,
    bindings: OperatorExecutionBindings,
    bundle: AgentBundle | None,
    evidence_path_hint: str,
    cancel: threading.Event | None,
    reservation: BudgetReservation | None = None,
) -> _ExecutionObservation:
    """Execute one scenario via the existing trusted world, external-agent, or MCP runner."""
    effective_spec = (
        _clamp_spec_boundaries(scenario_spec, reservation)
        if reservation is not None
        else scenario_spec
    )

    if campaign.target_kind == "world_reference":
        exec_name = bindings.executor_name or campaign.target_id
        ev, report = execute_world_spec(
            effective_spec,
            exec_name,
            evidence_path_hint=evidence_path_hint,
        )
        tool_seq = [t.tool for t in report.tool_trace]
        violated = [str(i) for i in report.oracle.invariants_violated]
        evaluated = list(effective_spec.verification.invariants) or violated
        incomp = [n for n in ev.uncertainty_notes if "never delivered" in n or "INCONCLUSIVE" in n]
        return _ExecutionObservation(
            evidence=ev,
            tool_sequence=tool_seq,
            executed_operations=list(ev.executed_operations),
            delivered_fault_kinds=list(ev.delivered_fault_kinds),
            delivered_fault_rules=list(ev.delivered_fault_rules),
            delivered_fault_events=ev.delivered_faults,
            violated_rules=violated,
            evaluated_rules=evaluated,
            replay_downgraded=False,
            trust_model=ev.trust_model,
            incomplete_observations=incomp,
        )

    if campaign.target_kind == "world_external_agent":
        if bindings.agent_manifest_path is None or bindings.session_runner is None:
            raise CampaignConfigurationError(
                "world_external_agent execution requires agent_manifest_path and session_runner"
            )
        ev, result = execute_external_world_spec(
            effective_spec,
            bindings.agent_manifest_path,
            runner=bindings.session_runner,
            evidence_path_hint=evidence_path_hint,
            bundle=bundle,
        )
        tool_seq = [t.tool for t in result.world_trace]
        violated = [str(i) for i in result.oracle.invariants_violated]
        evaluated = list(effective_spec.verification.invariants) or violated
        incomp = [n for n in ev.uncertainty_notes if "never delivered" in n or "INCONCLUSIVE" in n]
        return _ExecutionObservation(
            evidence=ev,
            tool_sequence=tool_seq,
            executed_operations=list(ev.executed_operations),
            delivered_fault_kinds=list(ev.delivered_fault_kinds),
            delivered_fault_rules=list(ev.delivered_fault_rules),
            delivered_fault_events=ev.delivered_faults,
            violated_rules=violated,
            evaluated_rules=evaluated,
            replay_downgraded=False,
            trust_model=ev.trust_model,
            incomplete_observations=incomp,
        )

    if bindings.mcp_manifest_path is None:
        raise CampaignConfigurationError("MCP execution requires mcp_manifest_path")
    mcp_ev, _proxy_bundle = execute_mcp_spec(
        effective_spec,
        manifest_path=bindings.mcp_manifest_path,
        agent_command=bindings.agent_command,
        cassette_path=bindings.cassette_path,
        live_target=bindings.live_target,
        allow_live_faults=campaign.allow_live_faults,
        authorized_env=campaign.authorized_env,
        allow_env=bindings.allow_env,
        evidence_path_hint=evidence_path_hint,
        timeout_seconds=effective_spec.execution_boundaries.max_wall_seconds,
        cancel=cancel,
    )
    proto = mcp_ev.protocol_report
    violated = [k.value for k, v in proto.checks.items() if v.value == "violated"]
    evaluated = [k.value for k, v in proto.checks.items() if v.value != "undetermined"]
    replay_downgraded = any(
        "replay" in note.lower() or "undetermined" in note.lower()
        for note in mcp_ev.uncertainty_notes
    )
    incomp = [
        f"undetermined_check:{k.value}"
        for k, v in proto.checks.items()
        if v.value == "undetermined"
    ]
    return _ExecutionObservation(
        evidence=mcp_ev,
        tool_sequence=list(mcp_ev.executed_operations),
        executed_operations=list(mcp_ev.executed_operations),
        delivered_fault_kinds=list(mcp_ev.delivered_fault_kinds),
        delivered_fault_rules=list(mcp_ev.delivered_fault_rules),
        delivered_fault_events=mcp_ev.delivered_faults,
        violated_rules=violated,
        evaluated_rules=evaluated,
        replay_downgraded=replay_downgraded,
        trust_model=mcp_ev.trust_model,
        incomplete_observations=incomp,
    )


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
                delivered_faults=len(run.delivered_fault_rules)
                if run.delivered_fault_rules
                else min(run.delivered_faults, run.scheduled_faults),
                executed_operations=run.executed_operations,
                delivered_fault_kinds=run.delivered_fault_kinds,
                verified_rules=run.invariants_or_checks_evaluated,
            )
    return tracker


def _ledger_from_state(state: CampaignState) -> CampaignBudgetLedger:
    acct = state.budget_accounting
    if acct is not None:
        return CampaignBudgetLedger(
            state.spec.budget,
            target_kind=state.spec.target_kind,
            initial_primary_executions=acct.primary_executions,
            initial_reproduction_executions=acct.reproduction_executions,
            initial_investigation_probes=acct.investigation_probes,
            initial_minimization_executions=acct.minimization_executions,
            initial_primary_tool_calls=acct.primary_tool_calls,
            initial_followup_tool_calls=acct.followup_tool_calls,
            initial_model_calls=acct.model_calls_used,
            initial_estimated_cost_usd=acct.estimated_inference_cost_usd,
            initial_elapsed_seconds=state.elapsed_seconds,
        )
    primary_tc = sum(r.tool_calls for r in state.runs if r.status == "completed")
    followup_tc = max(0, state.total_tool_calls - primary_tc)
    return CampaignBudgetLedger(
        state.spec.budget,
        target_kind=state.spec.target_kind,
        initial_primary_executions=len(state.runs),
        initial_primary_tool_calls=primary_tc,
        initial_followup_tool_calls=followup_tc,
        initial_model_calls=state.model_calls_used,
        initial_elapsed_seconds=state.elapsed_seconds,
    )


def recover_campaign(campaign_dir: Path) -> CampaignState:
    """Safely recover a campaign that crashed or was interrupted mid-run."""
    with acquire_campaign_lock(campaign_dir):
        return TransactionalCampaignStore(campaign_dir).recover()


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
    ledger: CampaignBudgetLedger,
) -> tuple[ComposableScenarioSpec | None, SelectionDecision | None, CampaignKnowledgeState]:
    """Choose the next scenario and return updated knowledge."""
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
        return cand_spec, decision, knowledge

    if not is_adaptive:
        return None, None, knowledge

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
        and ledger.reserve_model_call()
    ):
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
        return None, None, knowledge
    return picked[0], picked[1], knowledge


def _build_run_record(
    *,
    run_index: int,
    run_id: str,
    spec: ComposableScenarioSpec,
    campaign: CampaignSpec,
    obs: _ExecutionObservation,
    ev_file: Path,
    campaign_dir: Path,
    decision: SelectionDecision,
    sig: FailureSignature | None,
    fclass: Any,
) -> CampaignRunRecord:
    scheduled_rules = [e.rule_id for e in spec.fault_schedule.entries]
    deliv_rules = list(obs.delivered_fault_rules)
    return CampaignRunRecord(
        run_index=run_index,
        run_id=run_id,
        spec_id=spec.spec_id,
        spec_sha256=spec.canonical_sha256(),
        status="completed",
        verdict=obs.evidence.verdict,
        oracle_kind=campaign.verification_oracle,
        scheduled_faults=obs.evidence.scheduled_faults,
        delivered_faults=len(deliv_rules)
        if deliv_rules
        else min(obs.delivered_fault_events, obs.evidence.scheduled_faults),
        delivered_fault_events=obs.delivered_fault_events,
        scheduled_fault_rules=scheduled_rules,
        delivered_fault_rules=deliv_rules,
        delivered_fault_kinds=list(obs.delivered_fault_kinds),
        executed_operations=list(obs.executed_operations),
        invariants_or_checks_violated=list(obs.violated_rules),
        invariants_or_checks_evaluated=list(obs.evaluated_rules),
        incomplete_observations=list(obs.incomplete_observations),
        trust_model=obs.trust_model,
        fault_combination=combination_label(spec),
        tool_calls=obs.evidence.tool_calls,
        duration_ms=obs.evidence.duration_ms,
        failure_signature_id=sig.signature_id if sig is not None else None,
        failure_classification=fclass,
        evidence_file=str(ev_file.relative_to(campaign_dir)),
        selection=decision,
        spec=spec,
    )


def _make_budgeted_probe(
    *,
    kind: ExecutionKind,
    base_run_id: str,
    campaign: CampaignSpec,
    bindings: OperatorExecutionBindings,
    bundle: AgentBundle | None,
    ledger: CampaignBudgetLedger,
    store: TransactionalCampaignStore,
    intents: list[ExecutionIntentRecord],
    cancel: threading.Event | None,
) -> Any:
    probe_counter = [0]

    def _probe(cand_spec: ComposableScenarioSpec) -> ProbeOutcome:
        res, _reason = ledger.reserve_execution(
            kind,
            requested_tool_calls=cand_spec.execution_boundaries.max_tool_calls,
            requested_wall_seconds=cand_spec.execution_boundaries.max_wall_seconds,
        )
        if res is None:
            return ProbeOutcome(
                verdict=Verdict.INCONCLUSIVE,
                delivered_faults=0,
                invariants_or_checks_violated=[],
                tool_calls=0,
            )
        probe_counter[0] += 1
        probe_run_id = f"{base_run_id}_{kind[:4]}_{probe_counter[0]:02d}"
        intent = ExecutionIntentRecord(
            intent_id=f"int_{probe_run_id}",
            run_id=probe_run_id,
            kind=kind,
            spec_id=cand_spec.spec_id,
            spec_sha256=cand_spec.canonical_sha256(),
            reserved_tool_calls=res.tool_call_allowance,
            recorded_at_utc=_utc_now(),
            status="pending",
        )
        intents.append(intent)
        store.record_intent(intent=intent, run_index=0, spec=cand_spec)
        try:
            obs = _execute_one_spec(
                cand_spec,
                campaign=campaign,
                bindings=bindings,
                bundle=bundle,
                evidence_path_hint=f"probe-{probe_run_id}.json",
                cancel=cancel,
                reservation=res,
            )
            ledger.settle(res, actual_tool_calls=obs.evidence.tool_calls, executed=True)
            intents[-1] = intent.model_copy(update={"status": "committed"})
            store.clear_inflight(probe_run_id)
            return ProbeOutcome(
                verdict=obs.evidence.verdict,
                delivered_faults=obs.delivered_fault_events,
                invariants_or_checks_violated=list(obs.violated_rules),
                tool_calls=obs.evidence.tool_calls,
            )
        except (McpSubprocessError, ScenarioValidationError, ValueError):
            ledger.settle(res, actual_tool_calls=0, executed=True)
            intents[-1] = intent.model_copy(update={"status": "failed"})
            store.clear_inflight(probe_run_id)
            return ProbeOutcome(
                verdict=Verdict.INCONCLUSIVE,
                delivered_faults=0,
                invariants_or_checks_violated=[],
                tool_calls=0,
            )

    return _probe


def _run_failure_followups(
    *,
    campaign: CampaignSpec,
    sig: FailureSignature,
    next_spec: ComposableScenarioSpec,
    run_id: str,
    bindings: OperatorExecutionBindings,
    bundle: AgentBundle | None,
    plugin: WorldPlugin | None,
    manifest: WorkflowManifest | None,
    knowledge: CampaignKnowledgeState,
    ledger: CampaignBudgetLedger,
    store: TransactionalCampaignStore,
    intents: list[ExecutionIntentRecord],
    cancel: threading.Event | None,
) -> tuple[
    FailureSignature,
    CampaignKnowledgeState,
    list[CausalAttributionReport],
    list[MinimizationReport],
]:
    """Execute budgeted reproduction, causal attribution, and optional minimization."""
    new_attrs: list[CausalAttributionReport] = []
    new_mins: list[MinimizationReport] = []

    if campaign.reproduction.investigate_causality and ledger.remaining_tool_calls() > 0:
        attr_probe = _make_budgeted_probe(
            kind="attribution",
            base_run_id=run_id,
            campaign=campaign,
            bindings=bindings,
            bundle=bundle,
            ledger=ledger,
            store=store,
            intents=intents,
            cancel=cancel,
        )
        attr, _extra = investigate_failure(
            signature=sig,
            original_spec=next_spec,
            original_run_id=run_id,
            probe=attr_probe,
            world_plugin=plugin,
            manifest=manifest,
        )
        new_attrs.append(attr)
        sig = sig.model_copy(
            update={"classification": attr.classification, "reproduced": attr.reproduced}
        )
        repro_map = dict(knowledge.reproduction_outcomes)
        repro_map[sig.signature_id] = attr.reproduced
        knowledge = knowledge.model_copy(update={"reproduction_outcomes": repro_map})
    elif campaign.reproduction.reproduce_failures and ledger.remaining_tool_calls() > 0:
        repro_probe = _make_budgeted_probe(
            kind="reproduction",
            base_run_id=run_id,
            campaign=campaign,
            bindings=bindings,
            bundle=bundle,
            ledger=ledger,
            store=store,
            intents=intents,
            cancel=cancel,
        )
        repro_out = repro_probe(next_spec)
        repro_ok = repro_out.verdict is Verdict.VIOLATION
        sig = sig.model_copy(update={"reproduced": repro_ok})
        repro_map = dict(knowledge.reproduction_outcomes)
        repro_map[sig.signature_id] = repro_ok
        knowledge = knowledge.model_copy(update={"reproduction_outcomes": repro_map})

    if (
        campaign.reproduction.minimize_failures
        and sig.reproduced is not False
        and ledger.remaining_tool_calls() > 0
    ):
        min_probe = _make_budgeted_probe(
            kind="minimization",
            base_run_id=run_id,
            campaign=campaign,
            bindings=bindings,
            bundle=bundle,
            ledger=ledger,
            store=store,
            intents=intents,
            cancel=cancel,
        )
        min_rep, _min_calls = minimize_failure(
            signature=sig,
            original_spec=next_spec,
            original_run_id=run_id,
            probe=min_probe,
            max_attempts=min(
                campaign.reproduction.max_minimization_attempts,
                campaign.budget.max_minimization_attempts,
            ),
            world_plugin=plugin,
            manifest=manifest,
        )
        new_mins.append(min_rep)
        if min_rep.reduction_achieved:
            sig = sig.model_copy(update={"minimized_spec_sha256": min_rep.minimized_spec_sha256})

    return sig, knowledge, new_attrs, new_mins


def _run_parallel_batch(
    *,
    state: CampaignState,
    campaign: CampaignSpec,
    bindings: OperatorExecutionBindings,
    bundle: AgentBundle | None,
    store: TransactionalCampaignStore,
    queue: list[tuple[ComposableScenarioSpec, str, str]],
    tracker: ScenarioCoverageTracker,
    executed_keys: set[str],
    ledger: CampaignBudgetLedger,
    cancel: threading.Event | None,
) -> CampaignState:
    """Execute budgeted concurrent waves without overspending or discarding executed runs."""
    runs = list(state.runs)
    intents = list(state.intents)
    knowledge = state.knowledge
    final_status: CampaignStatus = "completed"
    stop_reason: str | None = "completed_plan"
    pending = list(queue)

    while pending:
        if cancel is not None and cancel.is_set():
            final_status = "cancelled"
            stop_reason = "operator_cancelled"
            break

        reason_now = ledger.exhaustion_reason("primary")
        if reason_now is not None:
            final_status = (
                "completed" if reason_now == "max_scenarios_reached" else "budget_exhausted"
            )
            stop_reason = reason_now
            break

        wave_size = min(len(pending), campaign.budget.concurrency_limit)
        wave_specs = pending[:wave_size]
        reservations = ledger.reserve_parallel_batch(
            len(wave_specs),
            per_spec_requested_tool_calls=[
                sp.execution_boundaries.max_tool_calls for sp, _, _ in wave_specs
            ],
            per_spec_requested_wall=[
                sp.execution_boundaries.max_wall_seconds for sp, _, _ in wave_specs
            ],
        )
        if not reservations:
            reason_after = ledger.exhaustion_reason("primary") or "max_tool_calls_reached"
            final_status = (
                "completed" if reason_after == "max_scenarios_reached" else "budget_exhausted"
            )
            stop_reason = reason_after
            break

        scheduled_items: list[
            tuple[
                int, str, ComposableScenarioSpec, str, str, BudgetReservation, ExecutionIntentRecord
            ]
        ] = []
        for offset, res in enumerate(reservations):
            sp, src, rsn = pending.pop(0)
            run_idx = len(runs) + offset + 1
            run_id = f"run_{run_idx:03d}_{sp.canonical_sha256()[:8]}"
            intent = ExecutionIntentRecord(
                intent_id=f"int_{run_id}",
                run_id=run_id,
                kind="primary",
                spec_id=sp.spec_id,
                spec_sha256=sp.canonical_sha256(),
                reserved_tool_calls=res.tool_call_allowance,
                recorded_at_utc=_utc_now(),
                status="pending",
            )
            intents.append(intent)
            store.record_intent(intent=intent, run_index=run_idx, spec=sp)
            scheduled_items.append((run_idx, run_id, sp, src, rsn, res, intent))

        def _exec_worker(
            item: tuple[
                int,
                str,
                ComposableScenarioSpec,
                str,
                str,
                BudgetReservation,
                ExecutionIntentRecord,
            ],
        ) -> tuple[
            int,
            str,
            ComposableScenarioSpec,
            str,
            str,
            BudgetReservation,
            ExecutionIntentRecord,
            _ExecutionObservation,
        ]:
            idx, rid, sp, src, rsn, res, intent = item
            obs = _execute_one_spec(
                sp,
                campaign=campaign,
                bindings=bindings,
                bundle=bundle,
                evidence_path_hint=str(store.runs_dir / f"{rid}.json"),
                cancel=cancel,
                reservation=res,
            )
            return idx, rid, sp, src, rsn, res, intent, obs

        with ThreadPoolExecutor(max_workers=len(scheduled_items)) as pool:
            results = list(pool.map(_exec_worker, scheduled_items))

        # Persist EVERY executed run unconditionally—never discard work that already ran.
        for run_idx, run_id, sp, src, rsn, res, intent, obs in results:
            ledger.settle(res, actual_tool_calls=obs.evidence.tool_calls, executed=True)
            ev_file = store.commit_evidence(run_id, obs.evidence.model_dump(mode="json"))
            executed_keys.add(semantic_key(sp))
            tracker.record_spec(sp)
            tracker.record_execution(
                scheduled_faults=obs.evidence.scheduled_faults,
                delivered_faults=len(obs.delivered_fault_rules)
                if obs.delivered_fault_rules
                else min(obs.delivered_fault_events, obs.evidence.scheduled_faults),
                executed_operations=obs.executed_operations,
                delivered_fault_kinds=obs.delivered_fault_kinds,
                verified_rules=obs.evaluated_rules,
            )
            combo = combination_label(sp)
            fclass = (
                classify_failure(
                    verdict=obs.evidence.verdict,
                    status="completed",
                    scheduled_faults=obs.evidence.scheduled_faults,
                    delivered_faults=obs.delivered_fault_events,
                    replay_downgraded=obs.replay_downgraded,
                )
                if obs.evidence.verdict is not Verdict.PASS
                else None
            )
            sig: FailureSignature | None = None
            if obs.evidence.verdict is Verdict.VIOLATION and fclass is not None:
                sig = build_failure_signature(
                    target_id=campaign.target_id,
                    environment_id=campaign.descriptor.environment_id,
                    oracle_kind=campaign.verification_oracle,
                    invariants_or_checks=obs.violated_rules,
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
            rec = _build_run_record(
                run_index=run_idx,
                run_id=run_id,
                spec=sp,
                campaign=campaign,
                obs=obs,
                ev_file=ev_file,
                campaign_dir=store.campaign_dir,
                decision=sel,
                sig=sig,
                fclass=fclass,
            )
            runs.append(rec)
            intents = [
                i.model_copy(update={"status": "committed"})
                if i.intent_id == intent.intent_id
                else i
                for i in intents
            ]
            knowledge = update_knowledge(
                knowledge, rec, tool_sequence=obs.tool_sequence, signature=sig
            )
            snap = ledger.snapshot()
            state = state.model_copy(
                update={
                    "status": "running",
                    "updated_at_utc": _utc_now(),
                    "runs": runs,
                    "intents": intents,
                    "knowledge": knowledge,
                    "total_tool_calls": snap.total_tool_calls,
                    "elapsed_seconds": snap.elapsed_seconds,
                    "model_calls_used": snap.model_calls_used,
                    "budget_accounting": snap,
                }
            )
            store.commit_checkpoint(state)
            store.clear_inflight(run_id)

    snap = ledger.snapshot()
    state = state.model_copy(
        update={
            "status": final_status,
            "updated_at_utc": _utc_now(),
            "runs": runs,
            "intents": intents,
            "knowledge": knowledge,
            "total_tool_calls": snap.total_tool_calls,
            "elapsed_seconds": snap.elapsed_seconds,
            "model_calls_used": snap.model_calls_used,
            "budget_accounting": snap,
            "stop_reason": stop_reason,
        }
    )
    store.commit_checkpoint(state)
    return state


def run_campaign(
    state: CampaignState,
    bindings: OperatorExecutionBindings,
    *,
    campaign_dir: Path,
    cancel: threading.Event | None = None,
) -> CampaignState:
    """Execute (or resume) a validated campaign with exclusive lock, budgets & crash safety."""
    with acquire_campaign_lock(campaign_dir):
        return _run_campaign_locked(state, bindings, campaign_dir=campaign_dir, cancel=cancel)


def _run_campaign_locked(
    state: CampaignState,
    bindings: OperatorExecutionBindings,
    *,
    campaign_dir: Path,
    cancel: threading.Event | None = None,
) -> CampaignState:
    if state.status in ("completed", "cancelled"):
        return state
    if state.status == "created":
        state = validate_campaign(state, bindings, campaign_dir=campaign_dir)
    else:
        _resolve_world_and_manifest(state.spec, bindings)

    plugin, manifest, bundle = _resolve_world_and_manifest(state.spec, bindings)
    campaign = state.spec
    store = TransactionalCampaignStore(campaign_dir, crash_hook=bindings.crash_hook)
    store.ensure_dirs()

    if store.has_pending_inflight():
        state = store.recover()

    cfg_fps = _config_fingerprints(campaign, bindings, plugin, bundle)
    ledger = _ledger_from_state(state)
    state = state.model_copy(
        update={
            "status": "running",
            "updated_at_utc": _utc_now(),
            "execution_config_fingerprints": cfg_fps,
            "budget_accounting": ledger.snapshot(),
            "stop_reason": None,
        }
    )
    store.commit_checkpoint(state)

    tracker = _rebuild_tracker(state)
    executed_keys: set[str] = {semantic_key(r.spec) for r in state.runs}
    knowledge = state.knowledge
    runs = list(state.runs)
    intents = list(state.intents)
    attributions = list(state.attributions)
    minimizations = list(state.minimizations)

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

    def _persist_checkpoint(
        status_now: CampaignStatus, reason_now: str | None = None
    ) -> CampaignState:
        nonlocal state
        snap = ledger.snapshot()
        state = state.model_copy(
            update={
                "status": status_now,
                "updated_at_utc": _utc_now(),
                "runs": runs,
                "intents": intents,
                "knowledge": knowledge,
                "total_tool_calls": snap.total_tool_calls,
                "elapsed_seconds": snap.elapsed_seconds,
                "model_calls_used": snap.model_calls_used,
                "attributions": attributions,
                "minimizations": minimizations,
                "budget_accounting": snap,
                "stop_reason": reason_now,
            }
        )
        store.commit_checkpoint(state)
        return state

    use_parallel = (
        not is_adaptive
        and campaign.strategy != "trace_aware"
        and campaign.budget.concurrency_limit > 1
        and campaign.target_kind == "world_reference"
        and bindings.pause_after_runs is None
    )
    if use_parallel and static_queue:
        return _run_parallel_batch(
            state=state,
            campaign=campaign,
            bindings=bindings,
            bundle=bundle,
            store=store,
            queue=static_queue,
            tracker=tracker,
            executed_keys=executed_keys,
            ledger=ledger,
            cancel=cancel,
        )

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
        exhaust = ledger.exhaustion_reason("primary")
        if exhaust is not None:
            final_status = "completed" if exhaust == "max_scenarios_reached" else "budget_exhausted"
            stop_reason = exhaust
            break

        step_index = len(runs) + 1
        next_spec, decision, knowledge = _select_step_scenario(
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
            ledger=ledger,
        )
        if next_spec is None or decision is None:
            final_status = "completed"
            stop_reason = "candidate_pool_exhausted"
            break

        run_id = f"run_{step_index:03d}_{next_spec.canonical_sha256()[:8]}"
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
                delivered_fault_events=0,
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

        reservation, res_reason = ledger.reserve_execution(
            "primary",
            requested_tool_calls=next_spec.execution_boundaries.max_tool_calls,
            requested_wall_seconds=next_spec.execution_boundaries.max_wall_seconds,
        )
        if reservation is None:
            final_status = (
                "completed" if res_reason == "max_scenarios_reached" else "budget_exhausted"
            )
            stop_reason = res_reason or "budget_exhausted"
            break

        intent = ExecutionIntentRecord(
            intent_id=f"int_{run_id}",
            run_id=run_id,
            kind="primary",
            spec_id=next_spec.spec_id,
            spec_sha256=next_spec.canonical_sha256(),
            reserved_tool_calls=reservation.tool_call_allowance,
            recorded_at_utc=_utc_now(),
            status="pending",
        )
        intents.append(intent)
        store.record_intent(intent=intent, run_index=step_index, spec=next_spec)

        ev_file = store.runs_dir / f"{run_id}.json"
        try:
            obs = _execute_one_spec(
                next_spec,
                campaign=campaign,
                bindings=bindings,
                bundle=bundle,
                evidence_path_hint=str(ev_file),
                cancel=cancel,
                reservation=reservation,
            )
        except McpSubprocessError as exc:
            ledger.settle(reservation, actual_tool_calls=0, executed=True)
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
                delivered_fault_events=0,
                scheduled_fault_rules=[e.rule_id for e in next_spec.fault_schedule.entries],
                fault_combination=combination_label(next_spec),
                tool_calls=0,
                duration_ms=0.0,
                failure_classification="infrastructure_failure",
                incomplete_observations=[str(exc)],
                selection=decision,
                error_message=str(exc),
                spec=next_spec,
            )
            runs.append(rec)
            intents[-1] = intent.model_copy(
                update={"status": "interrupted" if was_cancelled else "failed"}
            )
            runs_this_invocation += 1
            _persist_checkpoint("cancelled" if was_cancelled else "running")
            store.clear_inflight(run_id)
            if was_cancelled:
                final_status = "cancelled"
                stop_reason = "operator_cancelled_during_run"
                break
            continue

        ledger.settle(reservation, actual_tool_calls=obs.evidence.tool_calls, executed=True)
        ev_file = store.commit_evidence(run_id, obs.evidence.model_dump(mode="json"))

        tracker.record_spec(next_spec)
        tracker.record_execution(
            scheduled_faults=obs.evidence.scheduled_faults,
            delivered_faults=len(obs.delivered_fault_rules)
            if obs.delivered_fault_rules
            else min(obs.delivered_fault_events, obs.evidence.scheduled_faults),
            executed_operations=obs.executed_operations,
            delivered_fault_kinds=obs.delivered_fault_kinds,
            verified_rules=obs.evaluated_rules,
        )

        combo = combination_label(next_spec)
        fclass = (
            classify_failure(
                verdict=obs.evidence.verdict,
                status="completed",
                scheduled_faults=obs.evidence.scheduled_faults,
                delivered_faults=obs.delivered_fault_events,
                replay_downgraded=obs.replay_downgraded,
            )
            if obs.evidence.verdict is not Verdict.PASS
            else None
        )
        sig: FailureSignature | None = None
        is_new_sig = False
        if obs.evidence.verdict is Verdict.VIOLATION and fclass is not None:
            sig = build_failure_signature(
                target_id=campaign.target_id,
                environment_id=campaign.descriptor.environment_id,
                oracle_kind=campaign.verification_oracle,
                invariants_or_checks=obs.violated_rules,
                fault_combination=combo,
                classification=fclass,
                run_id=run_id,
            )
            is_new_sig = sig.signature_id not in knowledge.verified_failure_signatures

        # Commit primary checkpoint BEFORE running follow-ups so primary work can never be lost.
        intents[-1] = intent.model_copy(update={"status": "committed"})
        rec = _build_run_record(
            run_index=step_index,
            run_id=run_id,
            spec=next_spec,
            campaign=campaign,
            obs=obs,
            ev_file=ev_file,
            campaign_dir=campaign_dir,
            decision=decision,
            sig=sig,
            fclass=fclass,
        )
        runs.append(rec)
        runs_this_invocation += 1
        knowledge = update_knowledge(knowledge, rec, tool_sequence=obs.tool_sequence, signature=sig)
        _persist_checkpoint("running")
        store.clear_inflight(run_id)

        # Bounded follow-up attribution & minimization strictly within remaining campaign budgets.
        if (
            sig is not None
            and is_new_sig
            and campaign.target_kind != "mcp_live_authorized"
            and ledger.remaining_tool_calls() > 0
        ):
            sig, knowledge, new_attrs, new_mins = _run_failure_followups(
                campaign=campaign,
                sig=sig,
                next_spec=next_spec,
                run_id=run_id,
                bindings=bindings,
                bundle=bundle,
                plugin=plugin,
                manifest=manifest,
                knowledge=knowledge,
                ledger=ledger,
                store=store,
                intents=intents,
                cancel=cancel,
            )
            attributions.extend(new_attrs)
            minimizations.extend(new_mins)
            sigs_updated = dict(knowledge.verified_failure_signatures)
            sigs_updated[sig.signature_id] = sig
            knowledge = knowledge.model_copy(update={"verified_failure_signatures": sigs_updated})
            runs[-1] = runs[-1].model_copy(update={"failure_classification": sig.classification})
            _persist_checkpoint("running")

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
    """Safely resume a paused or interrupted campaign under an exclusive process lock."""
    with acquire_campaign_lock(campaign_dir):
        store = TransactionalCampaignStore(campaign_dir, crash_hook=bindings.crash_hook)
        state = store.load_state()
        if state.status == "running" or store.has_pending_inflight():
            state = store.recover()
        if state.status not in ("paused", "interrupted", "validated", "created"):
            return state
        return _run_campaign_locked(state, bindings, campaign_dir=campaign_dir, cancel=cancel)


def minimize_campaign_failure(
    campaign_dir: Path,
    *,
    signature_id: str,
    bindings: OperatorExecutionBindings,
    max_attempts: int = 12,
    ignore_campaign_budget: bool = False,
) -> MinimizationReport:
    """Minimize one verified failure signature while accounting for campaign budgets & locks."""
    with acquire_campaign_lock(campaign_dir):
        store = TransactionalCampaignStore(campaign_dir, crash_hook=bindings.crash_hook)
        state = store.load_state()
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

        intents = list(state.intents)
        if ignore_campaign_budget:
            budget_override = state.spec.budget.model_copy(
                update={
                    "max_tool_calls": min(5_000, state.total_tool_calls + max_attempts * 40),
                    "max_executions": None,
                    "max_minimization_attempts": max(
                        max_attempts, state.spec.budget.max_minimization_attempts
                    ),
                }
            )
            ledger = _ledger_from_state(
                state.model_copy(
                    update={"spec": state.spec.model_copy(update={"budget": budget_override})}
                )
            )
        else:
            ledger = _ledger_from_state(state)

        probe = _make_budgeted_probe(
            kind="minimization",
            base_run_id=orig_run.run_id,
            campaign=state.spec,
            bindings=bindings,
            bundle=bundle,
            ledger=ledger,
            store=store,
            intents=intents,
            cancel=None,
        )
        effective_attempts = min(max_attempts, state.spec.budget.max_minimization_attempts)
        report, _extra_calls = minimize_failure(
            signature=sig,
            original_spec=orig_run.spec,
            original_run_id=orig_run.run_id,
            probe=probe,
            max_attempts=effective_attempts,
            world_plugin=plugin,
            manifest=manifest,
        )
        sigs = dict(state.knowledge.verified_failure_signatures)
        if report.reduction_achieved:
            sigs[signature_id] = sig.model_copy(
                update={"minimized_spec_sha256": report.minimized_spec_sha256}
            )
        snap = ledger.snapshot()
        updated = state.model_copy(
            update={
                "updated_at_utc": _utc_now(),
                "intents": intents,
                "total_tool_calls": snap.total_tool_calls,
                "elapsed_seconds": snap.elapsed_seconds,
                "budget_accounting": snap,
                "knowledge": state.knowledge.model_copy(
                    update={"verified_failure_signatures": sigs}
                ),
                "minimizations": [*state.minimizations, report],
            }
        )
        store.commit_checkpoint(updated)
        return report


def build_campaign_report(state: CampaignState) -> CampaignReport:
    """Assemble a transparent campaign report strictly from observed execution evidence."""
    spec = state.spec
    desc = spec.descriptor

    executed = [r for r in state.runs if r.status == "completed"]
    invalid = [r for r in state.runs if r.status == "invalid"]
    interrupted = [r for r in state.runs if r.status in ("interrupted", "failed")]

    scheduled_rules_total = sum(r.scheduled_faults for r in executed)
    delivered_rules_total = sum(
        min(len(r.delivered_fault_rules), r.scheduled_faults)
        if r.delivered_fault_rules
        else min(r.delivered_faults, r.scheduled_faults)
        for r in executed
    )
    delivered_events_total = sum(
        r.delivered_fault_events if r.delivered_fault_events else r.delivered_faults
        for r in executed
    )
    delivered_rate = (
        round(delivered_rules_total / scheduled_rules_total, 4)
        if scheduled_rules_total > 0
        else 1.0
    )

    declared_ops = {op.name for op in desc.operations}
    # Strictly observed executed operations (NEVER inferred from planned fault_schedule!).
    exercised_ops: set[str] = set()
    for r in executed:
        exercised_ops.update(r.executed_operations)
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

    incomplete_obs: list[str] = []
    for r in state.runs:
        for item in r.incomplete_observations:
            incomplete_obs.append(f"{r.run_id}:{item}")

    notes: list[str] = []
    if spec.verification_oracle == "protocol_oracle":
        notes.append(
            "ProtocolOracle evaluates observed MCP protocol interactions only, never authoritative "
            "external business state."
        )
    if scheduled_rules_total > delivered_rules_total:
        notes.append(
            f"{scheduled_rules_total - delivered_rules_total} of {scheduled_rules_total} "
            "scheduled fault rules were never delivered and do not count as verified resilience."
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
        scheduled_faults=scheduled_rules_total,
        delivered_faults=delivered_events_total,
        scheduled_fault_rules=scheduled_rules_total,
        delivered_fault_rules=delivered_rules_total,
        delivered_fault_events=delivered_events_total,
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
        incomplete_observations=incomplete_obs[:64],
        failure_signatures=sigs,
        uncertainty_notes=notes,
        budget_accounting=state.budget_accounting,
        recovery_events_count=len(state.recovery_history),
        stop_reason=state.stop_reason,
    )


def export_campaign_evidence(
    state: CampaignState,
    *,
    out_path: Path | None = None,
) -> CampaignEvidenceExport:
    """Export a portable, complete, redacted campaign evidence bundle (zero raw cassettes)."""
    report = build_campaign_report(state)
    decisions = [r.selection for r in state.runs if r.selection is not None]
    env_fp = hashlib.sha256(
        json.dumps(
            state.spec.descriptor.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
    ).hexdigest()
    default_trust: TrustModel = (
        "trusted_operator_host"
        if state.spec.target_kind in ("mcp_replay", "mcp_live_authorized")
        else (
            state.runs[0].trust_model
            if state.runs
            else (
                "isolated_sandbox"
                if state.spec.target_kind == "world_external_agent"
                else "trusted_world_engine"
            )
        )
    )
    verif_auth = (
        "authoritative_committed_state"
        if state.spec.verification_oracle == "truth_oracle"
        else (
            "simulated_replay_outcome"
            if state.spec.target_kind == "mcp_replay"
            else "observed_protocol_behavior"
        )
    )
    run_outcomes: list[dict[str, object]] = [
        {
            "run_id": r.run_id,
            "run_index": r.run_index,
            "spec_id": r.spec_id,
            "spec_sha256": r.spec_sha256,
            "status": r.status,
            "verdict": r.verdict.value if r.verdict is not None else None,
            "scheduled_fault_rules": list(r.scheduled_fault_rules),
            "delivered_fault_rules": list(r.delivered_fault_rules),
            "delivered_fault_kinds": list(r.delivered_fault_kinds),
            "delivered_fault_events": r.delivered_fault_events,
            "executed_operations": list(r.executed_operations),
            "tool_calls": r.tool_calls,
            "failure_signature_id": r.failure_signature_id,
            "trust_model": r.trust_model,
        }
        for r in state.runs
    ]
    bundle = CampaignEvidenceExport(
        exported_at_utc=_utc_now(),
        campaign_id=state.campaign_id,
        campaign_spec_sha256=state.spec.canonical_sha256(),
        target_id=state.spec.target_id,
        target_version=state.spec.target_version,
        environment_fingerprint=env_fp,
        execution_config_fingerprints=dict(state.execution_config_fingerprints),
        strategy=state.spec.strategy,
        seed=state.spec.seed,
        verification_authority=verif_auth,
        trust_model=default_trust,
        scenario_fingerprints={r.spec_id: r.spec_sha256 for r in state.runs},
        report=report,
        selection_audit=decisions,
        intents=list(state.intents),
        run_outcomes=run_outcomes,
        attributions=list(state.attributions),
        minimizations=list(state.minimizations),
        recovery_history=list(state.recovery_history),
        budget_accounting=state.budget_accounting,
    )
    redacted_dict = redact_object(bundle.model_dump(mode="json"))
    sanitized = CampaignEvidenceExport.model_validate(redacted_dict)
    if out_path is not None:
        durable_write_json(out_path, sanitized.model_dump(mode="json"))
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


__all__ = [
    "CampaignConfigurationError",
    "CampaignLockError",
    "OperatorExecutionBindings",
    "build_campaign_report",
    "campaign_export_sha256",
    "create_campaign",
    "export_campaign_evidence",
    "load_campaign_state",
    "minimize_campaign_failure",
    "recover_campaign",
    "resume_campaign",
    "run_campaign",
    "save_campaign_state",
    "validate_campaign",
    "verify_campaign_export_integrity",
]
