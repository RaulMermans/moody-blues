"""Versioned contracts for adaptive testing campaigns, failure signatures, minimization, and export.

Schema versions:
- ``moody_blues.campaign_spec.v1``: Declarative campaign specification (no arbitrary executables)
- ``moody_blues.campaign_state.v1``: Persistent checkpointed lifecycle & knowledge state
- ``moody_blues.campaign_report.v1``: Transparent coverage, attribution, and uncertainty report
- ``moody_blues.campaign_export.v1``: Portable redacted campaign evidence bundle for external tools
"""

from __future__ import annotations

import hashlib
import json
from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from moody_blues.contracts.connectivity import (
    EnvironmentCapabilityDescriptor,
    ObservedWorkflowTrace,
)
from moody_blues.contracts.oracle import Verdict
from moody_blues.contracts.scenario_composition import (
    ComposableFaultKind,
    ComposableScenarioSpec,
    OracleKind,
    SafeLabel,
)

CAMPAIGN_SPEC_SCHEMA = "moody_blues.campaign_spec.v1"
CAMPAIGN_STATE_SCHEMA = "moody_blues.campaign_state.v1"
CAMPAIGN_REPORT_SCHEMA = "moody_blues.campaign_report.v1"
CAMPAIGN_EXPORT_SCHEMA = "moody_blues.campaign_export.v1"

CampaignStatus = Literal[
    "created",
    "validated",
    "running",
    "paused",
    "completed",
    "cancelled",
    "budget_exhausted",
    "failed",
    "interrupted",
]

CampaignStrategy = Literal[
    "fixed",
    "randomized",
    "combinatorial",
    "coverage_directed",
    "trace_aware",
    "adaptive_deterministic",
    "model_assisted",
]

CampaignTargetKind = Literal[
    "world_reference",
    "world_external_agent",
    "mcp_replay",
    "mcp_live_authorized",
]

TrustModel = Literal[
    "trusted_world_engine",
    "isolated_sandbox",
    "trusted_operator_host",
]

BudgetEnforcementLevel = Literal[
    "enforced_hard",
    "post_call_accounted",
    "advisory_estimate",
]

FailureClassification = Literal[
    "agent_defect",
    "fault_induced",
    "environment_defect",
    "invalid_scenario",
    "replay_limitation",
    "infrastructure_failure",
    "insufficient_evidence",
]


class _Contract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CampaignBudget(_Contract):
    """Operational ceilings enforced by trusted coordinator code (classified hard vs advisory)."""

    max_scenarios: int = Field(default=12, ge=1, le=200)
    max_executions: int | None = Field(default=None, ge=1, le=1_000)
    max_tool_calls: int = Field(default=200, ge=1, le=5_000)
    max_wall_seconds: float = Field(default=120.0, gt=0.0, le=3_600.0)
    max_model_calls: int = Field(default=0, ge=0, le=50)
    max_inference_cost_usd: float | None = Field(default=None, gt=0.0, le=100.0)
    concurrency_limit: int = Field(default=1, ge=1, le=8)
    max_complexity: int = Field(default=2, ge=1, le=3)
    max_reproduction_attempts: int = Field(default=20, ge=0, le=200)
    max_investigation_probes: int = Field(default=40, ge=0, le=400)
    max_minimization_attempts: int = Field(default=30, ge=0, le=300)


class BudgetAccountingSnapshot(_Contract):
    """Complete execution and budget accounting across primary runs and follow-up probes."""

    primary_executions: int = Field(default=0, ge=0)
    reproduction_executions: int = Field(default=0, ge=0)
    investigation_probes: int = Field(default=0, ge=0)
    minimization_executions: int = Field(default=0, ge=0)
    total_executions: int = Field(default=0, ge=0)
    primary_tool_calls: int = Field(default=0, ge=0)
    followup_tool_calls: int = Field(default=0, ge=0)
    total_tool_calls: int = Field(default=0, ge=0)
    model_calls_used: int = Field(default=0, ge=0)
    estimated_inference_cost_usd: float = Field(default=0.0, ge=0.0)
    elapsed_seconds: float = Field(default=0.0, ge=0.0)
    enforcement_levels: dict[str, BudgetEnforcementLevel] = Field(
        default_factory=dict[str, BudgetEnforcementLevel]
    )


class ExecutionIntentRecord(_Contract):
    """Transactional intent persisted before starting any primary or follow-up execution."""

    intent_id: str
    run_id: str
    kind: Literal["primary", "reproduction", "attribution", "minimization"] = "primary"
    spec_id: str
    spec_sha256: str
    reserved_tool_calls: int = Field(ge=0)
    recorded_at_utc: AwareDatetime
    status: Literal["pending", "committed", "interrupted", "failed"] = "pending"


class RecoveryEventRecord(_Contract):
    """Audit record of one transactional crash-recovery reconciliation action."""

    recovered_at_utc: AwareDatetime
    run_id: str
    action: Literal[
        "marked_interrupted",
        "replayed_orphaned_evidence",
        "cleared_stale_inflight",
        "quarantined_corrupt_artifact",
    ]
    detail: str


class StoppingConditions(_Contract):
    """Optional early-stop criteria evaluated after each persisted run."""

    stop_on_unique_failures: int | None = Field(default=None, ge=1, le=100)
    stop_on_coverage_plateau_steps: int | None = Field(default=None, ge=1, le=50)
    stop_on_first_critical: bool = False


class ReproductionPolicy(_Contract):
    """Controls automatic failure verification and minimization within a campaign."""

    reproduce_failures: bool = True
    investigate_causality: bool = True
    minimize_failures: bool = False
    max_minimization_attempts: int = Field(default=12, ge=1, le=50)


class CampaignSpec(_Contract):
    """Declarative specification for one bounded, reproducible testing campaign."""

    schema_version: Literal["moody_blues.campaign_spec.v1"] = CAMPAIGN_SPEC_SCHEMA
    campaign_name: SafeLabel
    target_id: SafeLabel
    target_version: str = Field(default="1.0.0", pattern=r"^\d+\.\d+\.\d+$")
    target_kind: CampaignTargetKind
    descriptor: EnvironmentCapabilityDescriptor
    allowed_faults: list[ComposableFaultKind] = Field(min_length=1, max_length=8)
    strategy: CampaignStrategy = "trace_aware"
    seed: int = Field(default=0, ge=0, le=(1 << 53) - 1)
    initial_specs: list[ComposableScenarioSpec] = Field(
        default_factory=list[ComposableScenarioSpec], max_length=64
    )
    authorized_env: SafeLabel | None = None
    allow_live_faults: bool = False
    verification_oracle: OracleKind
    budget: CampaignBudget = Field(default_factory=CampaignBudget)
    stopping: StoppingConditions = Field(default_factory=StoppingConditions)
    reproduction: ReproductionPolicy = Field(default_factory=ReproductionPolicy)

    @model_validator(mode="after")
    def _consistent_spec(self) -> Self:
        if self.target_kind in ("world_reference", "world_external_agent"):
            if self.descriptor.kind != "world":
                raise ValueError("world campaigns require a world EnvironmentCapabilityDescriptor")
            if self.verification_oracle != "truth_oracle":
                raise ValueError("world campaigns must use truth_oracle")
        else:
            if self.descriptor.kind == "world":
                raise ValueError("MCP campaigns require an MCP EnvironmentCapabilityDescriptor")
            if self.verification_oracle != "protocol_oracle":
                raise ValueError("MCP campaigns must use protocol_oracle")
        if self.target_kind == "mcp_live_authorized" and (
            not self.allow_live_faults or not self.authorized_env
        ):
            raise ValueError(
                "mcp_live_authorized campaigns require allow_live_faults=True and authorized_env"
            )
        if self.strategy == "model_assisted" and self.budget.max_model_calls == 0:
            raise ValueError("model_assisted strategy requires budget.max_model_calls >= 1")
        return self

    def canonical_sha256(self) -> str:
        raw = json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# --- Failure signatures, adaptive selection & knowledge state -------------------------------------


class FailureSignature(_Contract):
    """Stable identifier consolidating equivalent verified failures."""

    signature_id: str = Field(pattern=r"^fsig_[0-9a-f]{16}$")
    target_id: str
    environment_id: str
    oracle_kind: OracleKind
    invariants_or_checks: list[str]
    fault_combination: str
    classification: FailureClassification
    severity: Literal["critical", "high", "medium", "low"] = "high"
    first_seen_run_id: str
    occurrences: int = Field(default=1, ge=1)
    reproduced: bool | None = None
    minimized_spec_sha256: str | None = None


class SelectionScoreBreakdown(_Contract):
    """Transparent, inspectable ranking factors for one candidate scenario."""

    novelty: float = 0.0
    delivery_likelihood: float = 0.0
    unexplored_coverage: float = 0.0
    failure_followup: float = 0.0
    severity_weight: float = 0.0
    reproduction_confidence: float = 0.0
    cost_efficiency: float = 0.0
    redundancy_penalty: float = 0.0
    total_score: float = 0.0


class SelectionDecision(_Contract):
    """Audit record explaining why a scenario was selected and which prior run influenced it."""

    step_index: int = Field(ge=1)
    spec_id: str
    spec_sha256: str
    strategy: CampaignStrategy
    reason: str = Field(min_length=1, max_length=400)
    triggered_by_run_id: str | None = None
    proposal_source: Literal["deterministic", "initial_suite", "model_proposal"] = "deterministic"
    scores: SelectionScoreBreakdown = Field(default_factory=SelectionScoreBreakdown)


class CampaignRunRecord(_Contract):
    """Persisted record of one executed scenario inside a campaign."""

    run_index: int = Field(ge=1)
    run_id: str
    spec_id: str
    spec_sha256: str
    status: Literal["completed", "failed", "interrupted", "invalid"]
    verdict: Verdict | None = None
    oracle_kind: OracleKind
    scheduled_faults: int = Field(ge=0)
    delivered_faults: int = Field(ge=0)
    delivered_fault_events: int = Field(default=0, ge=0)
    scheduled_fault_rules: list[str] = Field(default_factory=list[str])
    delivered_fault_rules: list[str] = Field(default_factory=list[str])
    delivered_fault_kinds: list[str] = Field(default_factory=list[str])
    executed_operations: list[str] = Field(default_factory=list[str])
    invariants_or_checks_violated: list[str] = Field(default_factory=list[str])
    invariants_or_checks_evaluated: list[str] = Field(default_factory=list[str])
    incomplete_observations: list[str] = Field(default_factory=list[str])
    trust_model: TrustModel = "trusted_world_engine"
    fault_combination: str
    tool_calls: int = Field(ge=0)
    duration_ms: float = Field(ge=0.0)
    failure_signature_id: str | None = None
    failure_classification: FailureClassification | None = None
    evidence_file: str | None = None
    selection: SelectionDecision | None = None
    error_message: str | None = None
    spec: ComposableScenarioSpec


class CampaignHypothesis(_Contract):
    """An unverified working hypothesis tracked during a campaign (never treated as fact)."""

    hypothesis_id: str
    statement: str = Field(min_length=1, max_length=400)
    source: Literal["deterministic_adaptive", "model_proposal"]
    status: Literal["open", "supported_by_contrast", "refuted", "inconclusive"] = "open"
    supporting_run_ids: list[str] = Field(default_factory=list[str])


class CampaignKnowledgeState(_Contract):
    """Structured campaign-scoped knowledge (strictly isolated from permanent env semantics)."""

    observed_traces: list[ObservedWorkflowTrace] = Field(
        default_factory=list[ObservedWorkflowTrace]
    )
    observed_tool_counts: dict[str, int] = Field(default_factory=dict[str, int])
    tested_combinations: list[str] = Field(default_factory=list[str])
    verified_failure_signatures: dict[str, FailureSignature] = Field(
        default_factory=dict[str, FailureSignature]
    )
    successful_recovery_patterns: list[str] = Field(default_factory=list[str])
    undelivered_fault_triggers: list[str] = Field(default_factory=list[str])
    unresolved_hypotheses: list[CampaignHypothesis] = Field(
        default_factory=list[CampaignHypothesis]
    )
    reproduction_outcomes: dict[str, bool] = Field(default_factory=dict[str, bool])


# --- Causal attribution & scenario minimization (Sections 8 & 9) ----------------------------------


class ControlledVariantResult(_Contract):
    """Result of one controlled follow-up variant (clean control, ablation, timing, state)."""

    variant_kind: Literal[
        "reproduction",
        "clean_control",
        "remove_fault",
        "shift_timing",
        "simplify_initial_state",
        "reduce_span",
    ]
    description: str
    spec_sha256: str
    verdict: Verdict
    delivered_faults: int = Field(ge=0)
    invariants_or_checks_violated: list[str] = Field(default_factory=list[str])
    preserves_failure_signature: bool


class CausalAttributionReport(_Contract):
    """Controlled comparison report strengthening failure attribution without claiming proof."""

    signature_id: str
    original_run_id: str
    original_spec_sha256: str
    classification: FailureClassification
    reproduced: bool
    clean_control_violates: bool
    combination_required: bool
    minimal_triggering_faults: list[str] = Field(default_factory=list[str])
    variants_tested: list[ControlledVariantResult] = Field(
        default_factory=list[ControlledVariantResult]
    )
    causality_note: str = (
        "Controlled contrast evidence within this environment only; correlation or a single "
        "reproduction does not establish definitive general causality."
    )


class MinimizationAttempt(_Contract):
    """One recorded minimization step preserving full auditability."""

    attempt_index: int = Field(ge=1)
    reduction_kind: str
    spec_sha256: str
    fault_count: int = Field(ge=0)
    total_span: int = Field(ge=0)
    initial_records: int = Field(ge=0)
    verdict: Verdict
    preserved_failure: bool
    accepted: bool


class MinimizationReport(_Contract):
    """Bounded minimization outcome preserving original evidence untouched."""

    signature_id: str
    original_run_id: str
    original_spec_sha256: str
    original_fault_count: int = Field(ge=0)
    minimized_spec_sha256: str
    minimized_fault_count: int = Field(ge=0)
    reduction_achieved: bool
    attempts: list[MinimizationAttempt] = Field(default_factory=list[MinimizationAttempt])
    minimized_spec: ComposableScenarioSpec


# --- Persistent state, reporting & portable export (Sections 5, 12, 14) ---------------------------


class CampaignState(_Contract):
    """Checkpointed campaign state written atomically after every completed run."""

    schema_version: Literal["moody_blues.campaign_state.v1"] = CAMPAIGN_STATE_SCHEMA
    campaign_id: str = Field(pattern=r"^cmp_[0-9a-f]{16}$")
    status: CampaignStatus
    created_at_utc: AwareDatetime
    updated_at_utc: AwareDatetime
    spec: CampaignSpec
    runs: list[CampaignRunRecord] = Field(default_factory=list[CampaignRunRecord])
    knowledge: CampaignKnowledgeState = Field(default_factory=CampaignKnowledgeState)
    total_tool_calls: int = Field(default=0, ge=0)
    elapsed_seconds: float = Field(default=0.0, ge=0.0)
    model_calls_used: int = Field(default=0, ge=0)
    attributions: list[CausalAttributionReport] = Field(
        default_factory=list[CausalAttributionReport]
    )
    minimizations: list[MinimizationReport] = Field(default_factory=list[MinimizationReport])
    intents: list[ExecutionIntentRecord] = Field(default_factory=list[ExecutionIntentRecord])
    recovery_history: list[RecoveryEventRecord] = Field(default_factory=list[RecoveryEventRecord])
    budget_accounting: BudgetAccountingSnapshot | None = None
    execution_config_fingerprints: dict[str, str] = Field(default_factory=dict[str, str])
    stop_reason: str | None = None


class CampaignReport(_Contract):
    """Transparent campaign-level report (never collapses coverage/uncertainty into one score)."""

    schema_version: Literal["moody_blues.campaign_report.v1"] = CAMPAIGN_REPORT_SCHEMA
    campaign_id: str
    campaign_name: str
    status: CampaignStatus
    strategy: CampaignStrategy
    target_id: str
    target_kind: CampaignTargetKind
    environment_id: str
    oracle_kind: OracleKind
    planned_scenarios: int = Field(ge=0)
    executed_scenarios: int = Field(ge=0)
    valid_scenarios: int = Field(ge=0)
    invalid_scenarios: int = Field(ge=0)
    interrupted_scenarios: int = Field(ge=0)
    scheduled_faults: int = Field(ge=0)
    delivered_faults: int = Field(ge=0)
    scheduled_fault_rules: int = Field(default=0, ge=0)
    delivered_fault_rules: int = Field(default=0, ge=0)
    delivered_fault_events: int = Field(default=0, ge=0)
    delivered_fault_rate: float = Field(ge=0.0, le=1.0)
    operation_coverage: float = Field(ge=0.0, le=1.0)
    fault_mechanism_coverage: float = Field(ge=0.0, le=1.0)
    delivered_fault_coverage: float = Field(ge=0.0, le=1.0)
    combination_coverage: int = Field(ge=0)
    verification_coverage: float = Field(ge=0.0, le=1.0)
    pass_count: int = Field(ge=0)
    violation_count: int = Field(ge=0)
    inconclusive_count: int = Field(ge=0)
    unique_verified_failures: int = Field(ge=0)
    fault_induced_failures: int = Field(ge=0)
    baseline_agent_defects: int = Field(ge=0)
    reproduction_attempted: int = Field(ge=0)
    reproduction_succeeded: int = Field(ge=0)
    reproduction_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    minimized_failure_cases: int = Field(ge=0)
    total_tool_calls: int = Field(ge=0)
    model_calls_used: int = Field(default=0, ge=0)
    elapsed_seconds: float = Field(ge=0.0)
    remaining_unexplored_conditions: list[str] = Field(default_factory=list[str])
    incomplete_observations: list[str] = Field(default_factory=list[str])
    failure_signatures: list[FailureSignature] = Field(default_factory=list[FailureSignature])
    uncertainty_notes: list[str] = Field(default_factory=list[str])
    budget_accounting: BudgetAccountingSnapshot | None = None
    recovery_events_count: int = Field(default=0, ge=0)
    stop_reason: str | None = None


class CampaignEvidenceExport(_Contract):
    """Portable, redacted campaign evidence bundle for external consumers (no raw cassettes)."""

    schema_version: Literal["moody_blues.campaign_export.v1"] = CAMPAIGN_EXPORT_SCHEMA
    contains_unredacted_payloads: Literal[False] = False
    exported_at_utc: AwareDatetime
    campaign_id: str
    campaign_spec_sha256: str
    target_id: str = ""
    target_version: str = "1.0.0"
    environment_fingerprint: str = ""
    execution_config_fingerprints: dict[str, str] = Field(default_factory=dict[str, str])
    strategy: CampaignStrategy = "trace_aware"
    seed: int = 0
    verification_authority: str = "truth_oracle"
    trust_model: TrustModel = "trusted_world_engine"
    scenario_fingerprints: dict[str, str] = Field(default_factory=dict[str, str])
    report: CampaignReport
    selection_audit: list[SelectionDecision] = Field(default_factory=list[SelectionDecision])
    intents: list[ExecutionIntentRecord] = Field(default_factory=list[ExecutionIntentRecord])
    run_outcomes: list[dict[str, object]] = Field(default_factory=list[dict[str, object]])
    attributions: list[CausalAttributionReport] = Field(
        default_factory=list[CausalAttributionReport]
    )
    minimizations: list[MinimizationReport] = Field(default_factory=list[MinimizationReport])
    recovery_history: list[RecoveryEventRecord] = Field(default_factory=list[RecoveryEventRecord])
    budget_accounting: BudgetAccountingSnapshot | None = None
    uncertainty_statement: str = (
        "Campaign completion does not imply that every planned fault was delivered or that "
        "untested conditions are safe. ProtocolOracle findings evaluate observed protocol "
        "behavior only, never authoritative external business state."
    )
