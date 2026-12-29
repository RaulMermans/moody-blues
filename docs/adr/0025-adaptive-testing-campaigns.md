# ADR 0025 — Adaptive Testing Campaigns, Reproduction Authorization & Subprocess Isolation

- **Status:** Accepted
- **Date:** 2026-12-29
- **Sprint:** 28
- **Supersedes / Extends:** ADR 0022 (Composable Scenario Foundation), ADR 0023 (Composable Faults & Procedural Generation), ADR 0024 (Universal Connectivity & Discovery)

## Context

Sprint 27 qualified universal capability discovery, environment capability descriptors, a third synthetic world (`inventory`), and external execution across Python `mb-agent/1` agents and Python/TypeScript MCP consumers. Two gaps remained before automated multi-scenario testing campaigns could be introduced safely:

1. **Post-Sprint 27 source-code security review findings:**
   - Evidence reproduction (`scenario-reproduce`) previously read executable configuration (`manifest_path`, `agent_command`, `cassette_path`, `live_target`) directly from imported evidence JSON files. An untrusted evidence file could therefore steer command execution, local filesystem paths, or network targets.
   - External MCP subprocess execution (`execute_mcp_spec`) previously inherited `os.environ.copy()` (exposing host secrets such as `MOODY_VULTR_API_KEY` or `MOODY_OPERATOR_TOKEN`), placed the trusted proxy ledger in the same temporary directory exposed via `MOODY_PROXY_LEDGER`, lacked output byte caps, and did not kill the child process group on timeout or cancellation.
2. **Continuous adaptive exploration without parallel engines:**
   - Developers needed a way to run bounded, resumable multi-scenario testing campaigns that adapt scenario selection to observed traces, delivered faults, coverage gaps, and verified failure signatures—without building a second execution engine, proxy, sandbox, or Oracle, and without requiring an LLM.

## Decision

### 1. Evidence Data vs. Executable Configuration Separation

- Imported evidence JSON (`GeneratedRunEvidence`, `GeneratedMcpRunEvidence`, `CampaignEvidenceExport`) is **untrusted data**, never executable configuration.
- Evidence files store sanitized labels (`manifest_label`, `agent_command_label`) and SHA-256 fingerprints (`manifest_sha256`, `bundle_sha256`, `agent_command_sha256`, `cassette_sha256`), never raw host paths or auto-executed commands.
- `reproduce_world_evidence`, `reproduce_mcp_evidence`, `campaign-run`, `campaign-resume`, and `campaign-minimize` require the operator to explicitly supply local execution bindings (`--agent`, `--manifest`, `--cassette`/`--target`, `--agent-cmd`) and verify every SHA-256 fingerprint before running (`ReproductionAuthorizationError`, exit code 2 on mismatch).

### 2. Hardened External MCP Subprocess Boundary

- External MCP consumers run as explicitly labeled `operator_host_process` processes—**never equated with Docker container isolation**.
- Subprocess environments are built from a minimal `SAFE_BASE_ENV_KEYS` allowlist (`PATH`, `HOME`, `TMPDIR`, `LANG`, `LC_ALL`, `TZ`, `NODE_ENV`, `PYTHONNOUSERSITE`, `SSL_CERT_FILE`, `SSL_CERT_DIR`) plus explicitly operator-specified `--allow-env` keys. Host secrets are never inherited by default.
- The trusted proxy ledger and compiled fault plan live in a separate temporary directory (`mb-mcp-trusted-*`) never exposed via environment variables; the consumer only receives `MOODY_PROXY_CMD`, `MOODY_SCENARIO_SPEC_ID`, and a separate `MOODY_AGENT_CLAIM_FILE` capped at 8 KiB.
- Subprocesses run in their own POSIX session (`start_new_session=True`), with 256 KiB per-stream bounded output draining and full process-group termination (`os.killpg` `SIGTERM` → `SIGKILL`) on wall timeout or operator cancellation.

### 3. Campaign Orchestration Over Existing Engines

- Introduced `backend/moody_blues/contracts/campaigns.py` (`moody_blues.campaign_spec.v1`, `moody_blues.campaign_state.v1`, `moody_blues.campaign_report.v1`, `moody_blues.campaign_export.v1`) and `backend/moody_blues/campaigns/`:
  - `runner.py` orchestrates campaigns exclusively through `execute_world_spec`, `execute_external_world_spec`, and `execute_mcp_spec`—preserving `TruthOracle` vs `ProtocolOracle` separation verbatim.
  - Explicit lifecycle states (`created`, `validated`, `running`, `paused`, `completed`, `cancelled`, `budget_exhausted`, `failed`, `interrupted`) are checkpointed atomically to `state.json` and `runs/<run_id>.json` after every scenario.
  - An `inflight.json` marker written before each run enables `recover_campaign` to mark crashed/interrupted runs explicitly as `interrupted` without silently repeating state-changing operations.
- External `mb-agent/1` agents executed via CLI campaigns always run inside `DockerSandboxRunner` (no uncontained CLI mode).

### 4. Deterministic-First Adaptive Exploration, Attribution & Minimization

- Deterministic adaptive exploration (`adaptive_deterministic`) updates `CampaignKnowledgeState` strictly from trusted execution/Oracle outputs, generates validated follow-up variants around newly verified failures, scores candidates via inspectable `SelectionScoreBreakdown`, and records a `SelectionDecision` audit entry for every run.
- `FailureSignature` consolidates equivalent verified failures and classifies them transparently (`agent_defect`, `fault_induced`, `environment_defect`, `invalid_scenario`, `replay_limitation`, `infrastructure_failure`, `insufficient_evidence`).
- `investigate_failure` runs bounded controlled contrasts (exact reproduction, clean control, single-fault ablations, timing shift) without ever claiming definitive general causality.
- `minimize_failure` greedily reduces failing specs (fault count, span, trigger conditions, initial-state records) while preserving original evidence and leaving the Oracle and required invariants completely unchanged.

### 5. Optional Constrained Model-Assisted Proposals

- `ProposalModelPort` allows an optional LLM (or labeled `ScriptedProposalFixture` for offline testing) to propose candidate scenarios and hypotheses from a strictly sanitized JSON summary (zero free-form target/sandbox text).
- Every proposal is treated as untrusted input validated through Pydantic (`extra="forbid"`) and the 7-gate `validate_scenario_spec`. Invalid proposals are rejected without repair.
- Trusted code retains exclusive authority over execution, budgets, verification, evidence, verdicts, and stopping conditions. Live model-assisted Investigator maturity remains `EXPERIMENTAL` until comparative evidence demonstrates a clear advantage over deterministic baselines.

## Consequences

- **Positive:** Automated multi-scenario campaigns work headlessly across all three synthetic worlds, sandboxed external Python agents, and external MCP consumers with full reproducibility, crash safety, and auditable selection reasoning.
- **Trade-offs:** Operators must explicitly pass `--agent` / `--manifest` / `--cassette` / `--agent-cmd` when reproducing or resuming runs rather than pointing only at an evidence file; this friction is intentional and mandatory to prevent imported evidence from triggering arbitrary host execution.
- **Follow-on (Sprint 29):** External control-plane consumers currently pinned to `moody_blues.proxy_evidence.v1` (such as Reeprov `0.2.0-beta.1`) require a versioned V2 ingestion contract (specified in `docs/architecture/reeprov-v2-compatibility-spec.md`).
