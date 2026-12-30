"""Deterministic, model-independent adaptive exploration engine and campaign knowledge state.

After each persisted run, updates ``CampaignKnowledgeState`` from trusted Oracle/proxy evidence
only, generates validated dynamic follow-up candidate scenarios, transparently ranks them with
``SelectionScoreBreakdown``, and records why each scenario was chosen.
"""

from __future__ import annotations

from collections.abc import Sequence

from moody_blues.contracts.campaigns import (
    CampaignKnowledgeState,
    CampaignRunRecord,
    CampaignSpec,
    FailureSignature,
    SelectionDecision,
    SelectionScoreBreakdown,
)
from moody_blues.contracts.connectivity import ObservedWorkflowTrace
from moody_blues.contracts.mcp_proxy import WorkflowManifest
from moody_blues.contracts.oracle import Verdict
from moody_blues.contracts.scenario import READ_OPERATION
from moody_blues.contracts.scenario_composition import (
    AgentCapabilityProfile,
    ComposableScenarioSpec,
    EnvironmentSpec,
    FaultSchedule,
    FaultScheduleEntry,
    ReproductionMetadata,
    ScenarioParameters,
    derive_deterministic_seed,
)
from moody_blues.scenarios.coverage import (
    ScenarioCoverageTracker,
    combination_label,
    semantic_key,
    trigger_label,
)
from moody_blues.scenarios.generator import (
    GENERATOR_ID,
    GENERATOR_VERSION,
    GeneratorConfig,
    generate_scenarios,
)
from moody_blues.scenarios.validator import validate_scenario_spec
from moody_blues.world.plugin import WorldPlugin

_SEVERITY_BONUS: dict[str, float] = {
    "critical": 3.0,
    "high": 2.0,
    "medium": 1.0,
    "low": 0.5,
}


def update_knowledge(
    knowledge: CampaignKnowledgeState,
    record: CampaignRunRecord,
    *,
    tool_sequence: Sequence[str],
    signature: FailureSignature | None = None,
) -> CampaignKnowledgeState:
    """Update campaign knowledge strictly from trusted execution & Oracle evidence."""
    traces = list(knowledge.observed_traces)
    if tool_sequence and len(traces) < 32:
        traces.append(
            ObservedWorkflowTrace(
                trace_id=f"run-{record.run_index}",
                tool_sequence=list(tool_sequence)[:256],
                provenance="runtime_observed",
            )
        )

    counts = dict(knowledge.observed_tool_counts)
    per_run: dict[str, int] = {}
    for tool in tool_sequence:
        per_run[tool] = per_run.get(tool, 0) + 1
    for tool, n in per_run.items():
        counts[tool] = max(counts.get(tool, 0), n)

    tested = sorted(set(knowledge.tested_combinations) | {record.fault_combination})

    sigs = dict(knowledge.verified_failure_signatures)
    if signature is not None:
        existing = sigs.get(signature.signature_id)
        if existing is not None:
            sigs[signature.signature_id] = existing.model_copy(
                update={"occurrences": existing.occurrences + 1}
            )
        else:
            sigs[signature.signature_id] = signature

    recoveries = set(knowledge.successful_recovery_patterns)
    if record.verdict is Verdict.PASS and record.delivered_faults > 0:
        recoveries.add(record.fault_combination)

    undelivered = set(knowledge.undelivered_fault_triggers)
    if record.scheduled_faults > 0 and record.delivered_faults == 0:
        for entry in record.spec.fault_schedule.entries:
            undelivered.add(trigger_label(entry))

    return knowledge.model_copy(
        update={
            "observed_traces": traces,
            "observed_tool_counts": counts,
            "tested_combinations": tested,
            "verified_failure_signatures": sigs,
            "successful_recovery_patterns": sorted(recoveries),
            "undelivered_fault_triggers": sorted(undelivered),
        }
    )


def generate_candidate_pool(
    campaign: CampaignSpec,
    knowledge: CampaignKnowledgeState,
    *,
    step_index: int,
    world_plugin: WorldPlugin | None = None,
    manifest: WorkflowManifest | None = None,
) -> list[tuple[ComposableScenarioSpec, str | None, str]]:
    """Build validated deterministic candidates plus targeted failure follow-up variants.

    Returns tuples of ``(spec, triggered_by_run_id, origin_reason)``.
    """
    descriptor = campaign.descriptor
    if knowledge.observed_traces:
        merged_traces = [*descriptor.observed_traces, *knowledge.observed_traces][-16:]
        descriptor = descriptor.model_copy(update={"observed_traces": merged_traces})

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
    gen_seed = derive_deterministic_seed(campaign.seed, "adaptive-pool", str(step_index))
    base_suite = generate_scenarios(
        GeneratorConfig(
            environment=env_spec,
            agent_capabilities=agent_caps,
            permitted_faults=list(campaign.allowed_faults),
            execution_boundaries=descriptor.safe_boundaries,
            seed=gen_seed,
            max_scenarios=max(campaign.budget.max_scenarios * 2, 16),
            max_complexity=campaign.budget.max_complexity,
            strategy="coverage_directed",
            trace_aware=bool(descriptor.observed_traces),
        ),
        descriptor=descriptor,
        manifest=manifest,
        world_plugin=world_plugin,
    )

    out: list[tuple[ComposableScenarioSpec, str | None, str]] = [
        (spec, None, "coverage_pool") for spec in base_suite.specs
    ]

    # Targeted follow-up mutations around newly discovered verified failure signatures:
    # explore different initial-state profiles, timing shifts, and secondary error codes.
    variants = descriptor.initial_state_variants
    for sig_idx, sig in enumerate(knowledge.verified_failure_signatures.values()):
        base_seed = derive_deterministic_seed(
            campaign.seed, "followup", sig.signature_id, str(step_index)
        )
        # Find a base spec matching this signature's fault combo to mutate safely.
        matching = [s for s in base_suite.specs if combination_label(s) == sig.fault_combination]
        template = matching[0] if matching else (base_suite.specs[0] if base_suite.specs else None)
        if template is None:
            continue

        # 1. Vary initial-state profile while preserving the failure's fault schedule.
        for v_idx, variant in enumerate(variants[:4]):
            if variant.variant_id == template.parameters.initial_state_ref:
                continue
            item_seed = derive_deterministic_seed(base_seed, "state", variant.variant_id)
            data_vals = world_plugin.seed_data_values(item_seed) if world_plugin is not None else {}
            mutated = template.model_copy(
                update={
                    "spec_id": f"adp-{step_index}-{sig_idx}-st{v_idx}",
                    "parameters": ScenarioParameters(
                        seed=item_seed,
                        initial_state_ref=variant.variant_id,
                        parameter_overrides={**data_vals, **dict(variant.parameter_overrides)},
                        sequence_index=step_index,
                    ),
                    "reproduction": ReproductionMetadata(
                        generator_id=GENERATOR_ID,
                        generator_version=GENERATOR_VERSION,
                        seed=item_seed,
                        parent_spec_sha256=template.canonical_sha256(),
                        provenance_tags={
                            "adaptive_reason": "failure_state_variant",
                            "parent_signature": sig.signature_id,
                        },
                    ),
                }
            )
            if validate_scenario_spec(
                mutated, manifest=manifest, world_plugin=world_plugin, descriptor=descriptor
            ).valid:
                out.append(
                    (
                        mutated,
                        sig.first_seen_run_id,
                        f"Follow-up initial-state variation ({variant.variant_id}) for "
                        f"failure {sig.signature_id}",
                    )
                )

        # 2. Vary error_code / span on phantom_failure or stale_read entries.
        mutated_entries: list[FaultScheduleEntry] = []
        changed = False
        for entry in template.fault_schedule.entries:
            if entry.fault_kind == "phantom_failure" and entry.error_code != "unavailable":
                mutated_entries.append(
                    entry.model_copy(
                        update={
                            "rule_id": f"{entry.rule_id}-unavail"[:63],
                            "error_code": "unavailable",
                        }
                    )
                )
                changed = True
            elif entry.fault_kind == "stale_read" and entry.span < 4:
                mutated_entries.append(
                    entry.model_copy(update={"rule_id": f"{entry.rule_id}-s4"[:63], "span": 4})
                )
                changed = True
            else:
                mutated_entries.append(entry)
        if changed:
            item_seed = derive_deterministic_seed(base_seed, "fault-var")
            mutated = template.model_copy(
                update={
                    "spec_id": f"adp-{step_index}-{sig_idx}-fv",
                    "parameters": template.parameters.model_copy(update={"seed": item_seed}),
                    "fault_schedule": FaultSchedule(entries=mutated_entries),
                    "reproduction": ReproductionMetadata(
                        generator_id=GENERATOR_ID,
                        generator_version=GENERATOR_VERSION,
                        seed=item_seed,
                        parent_spec_sha256=template.canonical_sha256(),
                        provenance_tags={
                            "adaptive_reason": "failure_fault_variant",
                            "parent_signature": sig.signature_id,
                        },
                    ),
                }
            )
            if validate_scenario_spec(
                mutated, manifest=manifest, world_plugin=world_plugin, descriptor=descriptor
            ).valid:
                out.append(
                    (
                        mutated,
                        sig.first_seen_run_id,
                        f"Follow-up fault perturbation variant for failure {sig.signature_id}",
                    )
                )
    return out


def _delivery_likelihood(
    spec: ComposableScenarioSpec,
    knowledge: CampaignKnowledgeState,
    world_plugin: WorldPlugin | None,
) -> float:
    """Estimate probability in [0, 1] that scheduled faults will actually fire."""
    entries = spec.fault_schedule.entries
    if not entries:
        return 0.8  # clean control always executes cleanly
    undeliv = set(knowledge.undelivered_fault_triggers)
    counts = knowledge.observed_tool_counts
    read_tools: set[str] = (
        set(world_plugin.descriptor.shape.read_tools) if world_plugin is not None else set()
    )
    observed_reads = sum(counts.get(rt, 0) for rt in read_tools) if read_tools else 0

    scores: list[float] = []
    for entry in entries:
        tlabel = trigger_label(entry)
        if tlabel in undeliv:
            scores.append(0.1)
            continue
        if not counts:
            scores.append(0.85 if entry.trigger_on_call == 1 else 0.45)
            continue
        if entry.target_tool == READ_OPERATION and read_tools:
            max_seen = observed_reads
        else:
            max_seen = counts.get(entry.target_tool, 0)
        if entry.trigger_on_call == "all":
            scores.append(0.95 if max_seen >= 1 else 0.25)
        elif max_seen >= entry.trigger_on_call:
            scores.append(0.95)
        elif entry.trigger_on_call == 1:
            scores.append(0.65)
        else:
            scores.append(0.15)
    return round(sum(scores) / len(scores), 4)


def score_candidate(
    spec: ComposableScenarioSpec,
    *,
    tracker: ScenarioCoverageTracker,
    knowledge: CampaignKnowledgeState,
    executed_keys: set[str],
    world_plugin: WorldPlugin | None,
    triggered_by_run_id: str | None,
    origin_reason: str,
    proposal_source: str = "deterministic",
) -> SelectionScoreBreakdown:
    """Compute a transparent, deterministic utility score for one candidate scenario."""
    key = semantic_key(spec)
    is_dup = key in executed_keys
    cov_gain, tracker_dup = tracker.marginal_gain(spec)

    novelty = 0.0 if (is_dup or tracker_dup) else 4.0
    combo = combination_label(spec)
    unseen_combo_bonus = 2.5 if combo not in knowledge.tested_combinations and not is_dup else 0.0
    unexplored = min(cov_gain, 18.0) * 0.5 + unseen_combo_bonus
    delivery = _delivery_likelihood(spec, knowledge, world_plugin) * 6.0

    failure_followup = 0.0
    severity_weight = 0.0
    repro_conf = 0.0
    for sig in knowledge.verified_failure_signatures.values():
        # Cap exploitation pressure once a signature has already been probed >= 2 times so tight
        # budgets preserve exploration of genuinely untested fault combinations (Section 15).
        decay = 0.25 if sig.occurrences >= 2 else 1.0
        if triggered_by_run_id is not None and sig.first_seen_run_id == triggered_by_run_id:
            failure_followup = max(failure_followup, 2.0 * decay)
            severity_weight = max(
                severity_weight, _SEVERITY_BONUS.get(sig.severity, 1.0) * 0.5 * decay
            )
            if sig.reproduced is True:
                repro_conf = max(repro_conf, 0.75 * decay)
        elif combo == sig.fault_combination and not is_dup:
            failure_followup = max(failure_followup, 1.2 * decay)
            severity_weight = max(
                severity_weight, _SEVERITY_BONUS.get(sig.severity, 1.0) * 0.4 * decay
            )

    # Slight efficiency bonus for simpler fault schedules (lower expected tool-call cost).
    fault_n = len(spec.fault_schedule.entries)
    cost_efficiency = 1.5 if fault_n <= 1 else (0.8 if fault_n == 2 else 0.3)

    # Penalize semantic duplicates and already-proven recovery combinations.
    redundancy_penalty = 0.0
    if is_dup or tracker_dup:
        redundancy_penalty -= 100.0
    elif combo in knowledge.successful_recovery_patterns:
        redundancy_penalty -= 1.25
    if proposal_source == "model_proposal" and not is_dup:
        novelty += 0.5

    total = round(
        novelty
        + delivery
        + unexplored
        + failure_followup
        + severity_weight
        + repro_conf
        + cost_efficiency
        + redundancy_penalty,
        4,
    )
    return SelectionScoreBreakdown(
        novelty=round(novelty, 4),
        delivery_likelihood=round(delivery, 4),
        unexplored_coverage=round(unexplored, 4),
        failure_followup=round(failure_followup, 4),
        severity_weight=round(severity_weight, 4),
        reproduction_confidence=round(repro_conf, 4),
        cost_efficiency=round(cost_efficiency, 4),
        redundancy_penalty=round(redundancy_penalty, 4),
        total_score=total,
    )


def select_next_candidate(
    candidates: Sequence[tuple[ComposableScenarioSpec, str | None, str, str]],
    *,
    step_index: int,
    strategy: str,
    tracker: ScenarioCoverageTracker,
    knowledge: CampaignKnowledgeState,
    executed_keys: set[str],
    world_plugin: WorldPlugin | None,
) -> tuple[ComposableScenarioSpec, SelectionDecision] | None:
    """Rank all candidates and pick the highest-scoring non-duplicate scenario."""
    best_spec: ComposableScenarioSpec | None = None
    best_decision: SelectionDecision | None = None
    best_score = -1e9

    for spec, triggered_by, origin_reason, source in candidates:
        key = semantic_key(spec)
        if key in executed_keys:
            continue
        breakdown = score_candidate(
            spec,
            tracker=tracker,
            knowledge=knowledge,
            executed_keys=executed_keys,
            world_plugin=world_plugin,
            triggered_by_run_id=triggered_by,
            origin_reason=origin_reason,
            proposal_source=source,
        )
        if breakdown.total_score > best_score:
            best_score = breakdown.total_score
            best_spec = spec
            reason = (
                f"{origin_reason}; combo={combination_label(spec)}, "
                f"state={spec.parameters.initial_state_ref or 'default'}, "
                f"delivery={breakdown.delivery_likelihood:.2f}, "
                f"cov={breakdown.unexplored_coverage:.2f}, "
                f"followup={breakdown.failure_followup:.2f}"
            )
            prop_source = (
                "model_proposal"
                if source == "model_proposal"
                else ("initial_suite" if source == "initial_suite" else "deterministic")
            )
            best_decision = SelectionDecision(
                step_index=step_index,
                spec_id=spec.spec_id,
                spec_sha256=spec.canonical_sha256(),
                strategy=strategy,  # type: ignore[arg-type]
                reason=reason[:400],
                triggered_by_run_id=triggered_by,
                proposal_source=prop_source,
                scores=breakdown,
            )

    if best_spec is None or best_decision is None:
        return None
    return best_spec, best_decision
