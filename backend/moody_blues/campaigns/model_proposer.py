"""Optional, constrained model-assisted scenario proposal interface (Section 10).

Treats EVERY model output as an untrusted proposal:
- Strictly validated via Pydantic (``extra="forbid"``) and the 7-gate ``validate_scenario_spec``.
- Never repaired when malformed; invalid or out-of-policy proposals are rejected and counted.
- Never grants a model access to SQLite state, credentials, tool permissions, verification rules,
  resource budgets, or verdicts.
- Moody Blues works completely without any model; this module is strictly optional.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from moody_blues.contracts.campaigns import (
    CampaignHypothesis,
    CampaignKnowledgeState,
    CampaignSpec,
)
from moody_blues.contracts.mcp_proxy import WorkflowManifest
from moody_blues.contracts.scenario_composition import (
    AgentCapabilityProfile,
    ComposableFaultKind,
    ComposableScenarioSpec,
    EnvironmentSpec,
    FaultSchedule,
    FaultScheduleEntry,
    ReproductionMetadata,
    ScenarioParameters,
    VerificationExpectations,
    derive_deterministic_seed,
)
from moody_blues.scenarios.validator import validate_scenario_spec
from moody_blues.world.plugin import WorldPlugin


class ProposedFaultRule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    fault_kind: ComposableFaultKind
    target_tool: str = Field(min_length=1, max_length=128)
    trigger_on_call: int = Field(default=1, ge=1, le=20)
    span: int = Field(default=1, ge=1, le=6)
    error_code: Literal["timeout", "internal_error", "unavailable"] | None = None


class ProposedScenario(BaseModel):
    """Untrusted candidate proposal from a model; converted and 7-gate validated by trusted code."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rationale: str = Field(min_length=1, max_length=300)
    initial_state_ref: str | None = Field(default=None, min_length=1, max_length=64)
    faults: list[ProposedFaultRule] = Field(min_length=0, max_length=3)
    hypothesis: str | None = Field(default=None, min_length=1, max_length=300)


class ModelProposalBatch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    proposals: list[ProposedScenario] = Field(default_factory=list[ProposedScenario], max_length=6)
    hypotheses: list[str] = Field(default_factory=list[str], max_length=4)


class ProposalModelPort(Protocol):
    """Minimal sanitized prompt -> JSON proposal port (live LLM or labeled offline fixture)."""

    @property
    def evidence_source(self) -> Literal["live_provider", "local_ollama", "offline_fixture"]: ...

    def propose_json(self, sanitized_summary: str) -> str: ...


class ScriptedProposalFixture:
    """Labeled offline fixture for unit-testing model proposal validation & rejection paths.

    NEVER live LLM evidence.
    """

    def __init__(self, responses: Sequence[str]) -> None:
        self._responses = list(responses)
        self._idx = 0

    @property
    def evidence_source(self) -> Literal["live_provider", "local_ollama", "offline_fixture"]:
        return "offline_fixture"

    def propose_json(self, sanitized_summary: str) -> str:
        del sanitized_summary
        if self._idx >= len(self._responses):
            return json.dumps({"proposals": [], "hypotheses": []})
        out = self._responses[self._idx]
        self._idx += 1
        return out


class ModelProposalResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    accepted_specs: list[ComposableScenarioSpec] = Field(
        default_factory=list[ComposableScenarioSpec]
    )
    accepted_reasons: list[str] = Field(default_factory=list[str])
    rejected_count: int = Field(default=0, ge=0)
    rejection_reasons: list[str] = Field(default_factory=list[str])
    hypotheses: list[CampaignHypothesis] = Field(default_factory=list[CampaignHypothesis])


def build_sanitized_observation_summary(
    campaign: CampaignSpec, knowledge: CampaignKnowledgeState
) -> str:
    """Build a strictly structured, free-text-free observation summary for a proposal model."""
    summary = {
        "environment_id": campaign.descriptor.environment_id,
        "kind": campaign.descriptor.kind,
        "allowed_faults": list(campaign.allowed_faults),
        "operations": [
            {"name": op.name, "category": op.category, "confirmed": op.confirmed}
            for op in campaign.descriptor.operations
        ],
        "initial_state_variants": [
            v.variant_id for v in campaign.descriptor.initial_state_variants
        ],
        "observed_tool_counts": dict(knowledge.observed_tool_counts),
        "tested_combinations": list(knowledge.tested_combinations)[:24],
        "undelivered_fault_triggers": list(knowledge.undelivered_fault_triggers)[:16],
        "verified_failures": [
            {
                "signature_id": sig.signature_id,
                "fault_combination": sig.fault_combination,
                "invariants_or_checks": list(sig.invariants_or_checks),
                "classification": sig.classification,
            }
            for sig in knowledge.verified_failure_signatures.values()
        ],
    }
    return json.dumps(summary, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def request_validated_model_proposals(
    *,
    model: ProposalModelPort,
    campaign: CampaignSpec,
    knowledge: CampaignKnowledgeState,
    step_index: int,
    world_plugin: WorldPlugin | None = None,
    manifest: WorkflowManifest | None = None,
) -> ModelProposalResult:
    """Ask the optional model for candidate proposals and enforce every trusted safety gate."""
    raw = model.propose_json(build_sanitized_observation_summary(campaign, knowledge))
    try:
        batch = ModelProposalBatch.model_validate_json(raw)
    except (ValidationError, ValueError) as exc:
        return ModelProposalResult(
            rejected_count=1,
            rejection_reasons=[f"malformed_model_proposal: {type(exc).__name__}"],
        )

    descriptor = campaign.descriptor
    allowed_fault_set = set(campaign.allowed_faults)
    variants_by_id = {
        v.variant_id: dict(v.parameter_overrides) for v in descriptor.initial_state_variants
    }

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
    verification = (
        VerificationExpectations(
            oracle_kind="truth_oracle",
            invariants=list(descriptor.verification.invariants),
        )
        if descriptor.kind == "world"
        else VerificationExpectations(
            oracle_kind="protocol_oracle",
            protocol_checks=list(descriptor.verification.protocol_checks),
        )
    )

    accepted_specs: list[ComposableScenarioSpec] = []
    accepted_reasons: list[str] = []
    rejected_count = 0
    rejection_reasons: list[str] = []

    for idx, prop in enumerate(batch.proposals):
        if len(prop.faults) > campaign.budget.max_complexity:
            rejected_count += 1
            rejection_reasons.append(f"proposal[{idx}]: exceeds max_complexity")
            continue
        disallowed = [f.fault_kind for f in prop.faults if f.fault_kind not in allowed_fault_set]
        if disallowed:
            rejected_count += 1
            rejection_reasons.append(f"proposal[{idx}]: disallowed fault kinds {disallowed}")
            continue
        state_ref = prop.initial_state_ref
        if state_ref is not None and variants_by_id and state_ref not in variants_by_id:
            rejected_count += 1
            rejection_reasons.append(f"proposal[{idx}]: unknown initial_state_ref {state_ref!r}")
            continue

        item_seed = derive_deterministic_seed(
            campaign.seed, "model-prop", str(step_index), str(idx)
        )
        data_vals = world_plugin.seed_data_values(item_seed) if world_plugin is not None else {}
        base_overrides = variants_by_id.get(state_ref, {}) if state_ref else {}
        entries = [
            FaultScheduleEntry(
                rule_id=f"mp-{step_index}-{idx}-{f_idx}",
                fault_kind=f.fault_kind,
                target_tool=f.target_tool,
                trigger_on_call=f.trigger_on_call,
                span=f.span,
                error_code=f.error_code if f.fault_kind == "phantom_failure" else None,
                sequence_order=f_idx,
            )
            for f_idx, f in enumerate(prop.faults)
        ]
        try:
            spec = ComposableScenarioSpec(
                spec_id=f"mp-{campaign.seed}-{step_index}-{idx}",
                environment=env_spec,
                agent_capabilities=agent_caps,
                parameters=ScenarioParameters(
                    seed=item_seed,
                    initial_state_ref=state_ref or "default",
                    parameter_overrides={**data_vals, **base_overrides},
                    sequence_index=step_index,
                ),
                fault_schedule=FaultSchedule(entries=entries),
                execution_boundaries=descriptor.safe_boundaries,
                verification=verification,
                reproduction=ReproductionMetadata(
                    generator_id="moody-blues-model-proposer",
                    generator_version="0.1.0",
                    seed=item_seed,
                    provenance_tags={
                        "proposal_source": "model_proposal",
                        "evidence_source": model.evidence_source,
                    },
                ),
            )
        except ValidationError as exc:
            rejected_count += 1
            rejection_reasons.append(f"proposal[{idx}]: contract error ({exc.errors()[0]['msg']})")
            continue

        report = validate_scenario_spec(
            spec, manifest=manifest, world_plugin=world_plugin, descriptor=descriptor
        )
        if not report.valid:
            rejected_count += 1
            issue_codes = ", ".join(i.code for i in report.issues)
            rejection_reasons.append(f"proposal[{idx}]: rejected by validator ({issue_codes})")
            continue

        accepted_specs.append(spec)
        accepted_reasons.append(f"Model proposal: {prop.rationale}")

    hyps = [
        CampaignHypothesis(
            hypothesis_id=f"hyp-{step_index}-{h_idx}",
            statement=text[:400],
            source="model_proposal",
            status="open",
        )
        for h_idx, text in enumerate(batch.hypotheses)
        if text.strip()
    ]
    return ModelProposalResult(
        accepted_specs=accepted_specs,
        accepted_reasons=accepted_reasons,
        rejected_count=rejected_count,
        rejection_reasons=rejection_reasons,
        hypotheses=hyps,
    )
