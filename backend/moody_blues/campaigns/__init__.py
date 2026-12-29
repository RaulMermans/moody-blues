"""Adaptive testing campaigns: orchestration, exploration, attribution, minimization."""

from moody_blues.campaigns.adaptive import (
    generate_candidate_pool,
    score_candidate,
    select_next_candidate,
    update_knowledge,
)
from moody_blues.campaigns.benchmark import (
    BENCHMARK_STRATEGIES,
    CampaignBenchmarkReport,
    CampaignBenchmarkRow,
    run_campaign_benchmark,
)
from moody_blues.campaigns.investigation import (
    ProbeOutcome,
    investigate_failure,
    minimize_failure,
)
from moody_blues.campaigns.model_proposer import (
    ModelProposalResult,
    ProposalModelPort,
    ScriptedProposalFixture,
    build_sanitized_observation_summary,
    request_validated_model_proposals,
)
from moody_blues.campaigns.runner import (
    CampaignConfigurationError,
    OperatorExecutionBindings,
    build_campaign_report,
    campaign_export_sha256,
    create_campaign,
    export_campaign_evidence,
    load_campaign_state,
    minimize_campaign_failure,
    recover_campaign,
    resume_campaign,
    run_campaign,
    save_campaign_state,
    validate_campaign,
    verify_campaign_export_integrity,
)
from moody_blues.campaigns.signatures import (
    build_failure_signature,
    classify_failure,
    classify_severity,
    compute_signature_id,
)

__all__ = [
    "BENCHMARK_STRATEGIES",
    "CampaignBenchmarkReport",
    "CampaignBenchmarkRow",
    "CampaignConfigurationError",
    "ModelProposalResult",
    "OperatorExecutionBindings",
    "ProbeOutcome",
    "ProposalModelPort",
    "ScriptedProposalFixture",
    "build_campaign_report",
    "build_failure_signature",
    "build_sanitized_observation_summary",
    "campaign_export_sha256",
    "classify_failure",
    "classify_severity",
    "compute_signature_id",
    "create_campaign",
    "export_campaign_evidence",
    "generate_candidate_pool",
    "investigate_failure",
    "load_campaign_state",
    "minimize_campaign_failure",
    "minimize_failure",
    "recover_campaign",
    "request_validated_model_proposals",
    "resume_campaign",
    "run_campaign",
    "run_campaign_benchmark",
    "save_campaign_state",
    "score_candidate",
    "select_next_candidate",
    "update_knowledge",
    "validate_campaign",
    "verify_campaign_export_integrity",
]
