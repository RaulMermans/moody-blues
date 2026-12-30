export type CampaignSummaryItem = {
  campaign_id: string;
  campaign_name: string;
  visibility: "public_demo" | "private";
  status: string;
  strategy: string;
  target_id: string;
  target_kind: string;
  oracle_kind: string;
  executed_scenarios: number;
  planned_scenarios: number;
  delivered_fault_rules: number;
  scheduled_fault_rules: number;
  unique_verified_failures: number;
  reproduction_rate: number | null;
  verification_status: string;
  signer_key_id: string | null;
  verification_authority: string;
};

export type CampaignListResponse = {
  schema_version: string;
  access_role: "public_demo" | "campaign_reader" | "operator";
  campaigns: CampaignSummaryItem[];
};

export type CampaignFailureSignature = {
  signature_id: string;
  classification: string;
  severity: string;
  fault_combination: string;
  invariants_or_checks: string[];
  occurrences: number;
  reproduced: boolean | null;
  minimized_spec_sha256: string | null;
};

export type CampaignBudgetAccounting = {
  primary_executions: number;
  reproduction_executions: number;
  investigation_probes: number;
  minimization_executions: number;
  total_executions: number;
  primary_tool_calls: number;
  followup_tool_calls: number;
  total_tool_calls: number;
  model_calls_used: number;
  elapsed_seconds: number;
  enforcement_levels: Record<string, string>;
};

export type CampaignMinimizationSummary = {
  signature_id: string;
  original_fault_count: number;
  minimized_fault_count: number;
  reduction_achieved: boolean;
  minimized_spec_sha256: string;
};

export type CampaignVerificationResult = {
  status: string;
  exit_code: number;
  verified_export_sha256?: string | null;
  signer_key_id: string | null;
  producer_id: string | null;
  verification_authority: string | null;
  checks_passed: string[];
  issues: { code: string; message: string }[];
  attribution_note: string;
};

export type CampaignDetailResponse = {
  schema_version: string;
  visibility: "public_demo" | "private";
  export: {
    campaign_id: string;
    campaign_spec_sha256: string;
    target_id: string;
    target_version: string;
    strategy: string;
    seed: number;
    verification_authority: string;
    trust_model: string;
    uncertainty_statement: string;
    report: {
      campaign_name: string;
      status: string;
      oracle_kind: string;
      planned_scenarios: number;
      executed_scenarios: number;
      interrupted_scenarios: number;
      scheduled_fault_rules: number;
      delivered_fault_rules: number;
      delivered_fault_events: number;
      delivered_fault_rate: number;
      operation_coverage: number;
      delivered_fault_coverage: number;
      pass_count: number;
      violation_count: number;
      inconclusive_count: number;
      unique_verified_failures: number;
      fault_induced_failures: number;
      baseline_agent_defects: number;
      reproduction_attempted: number;
      reproduction_succeeded: number;
      reproduction_rate: number | null;
      minimized_failure_cases: number;
      total_tool_calls: number;
      elapsed_seconds: number;
      remaining_unexplored_conditions: string[];
      uncertainty_notes: string[];
      failure_signatures: CampaignFailureSignature[];
      stop_reason: string | null;
    };
    minimizations: CampaignMinimizationSummary[];
    budget_accounting: CampaignBudgetAccounting | null;
  };
  verification: CampaignVerificationResult;
};
