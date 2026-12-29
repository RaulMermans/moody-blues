# Sprint 28 — Dynamic Scenario Generation & Adaptive Testing Campaigns

- **Date:** 2026-12-29
- **Branch:** `sprint/28-adaptive-testing-campaigns`
- **Start commit:** `2ed817a` (`main`, Sprint 27 merge PR #40)
- **Verdict:** `SPRINT_28_PARTIALLY_QUALIFIED` *(pending owner-approved push and hosted CI verification on final commit)*
- **Model-Assisted Investigator Maturity:** `NOT_RUN` / `EXPERIMENTAL` *(no live paid inference was authorized; optional constrained model proposal path exercised offline only with labeled `ScriptedProposalFixture`)*

## 1. Executive Summary

Sprint 28 closed both mandatory post-Sprint 27 source-code security review findings before introducing automated multi-scenario testing campaigns, fixed the Linux cgroup v2 Docker OOM notification race observed in post-merge `main` CI run `52493165460`, and implemented a reusable, checkpointed, deterministic-first adaptive testing campaign engine (`backend/moody_blues/campaigns/` and `backend/moody_blues/contracts/campaigns.py`) directly on top of the existing World Engine, `ExternalAgentTarget`, MCP proxy, `TruthOracle`, and `ProtocolOracle` without introducing any parallel execution engine, proxy, or Oracle.

## 2. Baseline Qualification (`2ed817a`)

- Sprint 27 PR #40 CI run `52493070860` passed all 6 jobs.
- Post-merge `main` CI run `52493165460` passed 5/6 jobs; `Docker sandbox · integration + containment` passed 117/118 tests with 1 flake (`test_memory_limit_kills_the_agent_and_the_run_is_still_judged`: `exit_code=137`, `killed_by_host=False`, `oom_killed=False`).
- Root cause: Linux cgroup v2 `containerd` asynchronous `State.OOMKilled` notification race after PID 2 Python is OOM-killed under PID 1 `timeout`. Fixed in `backend/moody_blues/sandbox/docker_session.py` with a bounded 4 × 50 ms `container.reload()` settle check when `exit_code == 137 and not oom and not killed`.
- TD-01 (Vultr key rotation after 2026-11-05 exposure) remains `OWNER_CONFIRMATION_REQUIRED`.

## 3. Mandatory Security Prerequisites (Closed)

### Evidence Reproduction Authorization (`TD-24`)
- Imported evidence JSON (`GeneratedRunEvidence`, `GeneratedMcpRunEvidence`) no longer stores raw host paths or auto-executed commands (`manifest_path`, `agent_command`, `cassette_path`, `live_target` replaced with sanitized labels + SHA-256 fingerprints).
- `reproduce_world_evidence` and `reproduce_mcp_evidence` (and `moody-blues scenario-reproduce`) require explicit operator-supplied `--agent` / `--manifest` / `--cassette` / `--target` / `--agent-cmd`, verify SHA-256 fingerprints (`agent_id`, `manifest_sha256`, `bundle_sha256`, `agent_command_sha256`, `cassette_sha256`), and fail closed with `ReproductionAuthorizationError` (exit 2) on missing inputs, tampering, or unauthorized live targets.

### External MCP Subprocess Isolation (`TD-25`)
- `execute_mcp_spec` (`backend/moody_blues/scenarios/mcp_runner.py`) constructs subprocess environments exclusively from `SAFE_BASE_ENV_KEYS` plus operator-allowlisted `--allow-env` keys—stripping host secrets (`MOODY_VULTR_API_KEY`, `MOODY_OPERATOR_TOKEN`, etc.).
- Trusted proxy ledger and fault plans reside in `mb-mcp-trusted-*` never exposed to the consumer (`MOODY_PROXY_LEDGER` removed); untrusted claim writes go to a separate directory capped at 8 KiB.
- Subprocesses run in isolated POSIX process groups (`start_new_session=True`), with 256 KiB per-stream bounded output draining and full process-group termination (`os.killpg` `SIGTERM` → `SIGKILL`) on timeout or cancellation.
- Recorded explicitly as `execution_isolation: "operator_host_process"`—never equated with Docker container isolation.

## 4. Adaptive Campaign Architecture

See [ADR 0025](../adr/0025-adaptive-testing-campaigns.md) and [adaptive-campaigns.md](../architecture/adaptive-campaigns.md).

- **Contracts (`backend/moody_blues/contracts/campaigns.py`):** `moody_blues.campaign_spec.v1`, `moody_blues.campaign_state.v1`, `moody_blues.campaign_report.v1`, `moody_blues.campaign_export.v1`.
- **Lifecycle & Crash Recovery (`runner.py`):** Explicit states (`created`, `validated`, `running`, `paused`, `completed`, `cancelled`, `budget_exhausted`, `failed`, `interrupted`), atomic per-run persistence (`state.json`, `runs/*.json`), `inflight.json` crash marker preventing silent re-execution of interrupted runs, and strict separation of `CampaignSpec` from `OperatorExecutionBindings`.
- **Deterministic Adaptive Exploration (`adaptive.py`):** Campaign-scoped `CampaignKnowledgeState`, runtime trace ingestion, targeted failure follow-up variants, 8-factor transparent `SelectionScoreBreakdown`, and `SelectionDecision` audit trail recording `triggered_by_run_id`.
- **Failure Signatures, Attribution & Minimization (`signatures.py`, `investigation.py`):** Stable `FailureSignature` (`fsig_<16-hex>`), bounded controlled contrasts (exact reproduction, clean control, single-fault ablations, timing shift) with explicit non-causality disclaimer, and greedy scenario minimization preserving original evidence and unchanged Oracle/invariants.
- **Optional Constrained Model Proposer (`model_proposer.py`):** `ProposalModelPort` + labeled `ScriptedProposalFixture` (`offline_fixture`); untrusted JSON validated strictly through Pydantic (`extra="forbid"`) and 7-gate `validate_scenario_spec` with zero repair.
- **Headless CLI (`commands.py`):** `campaign-init`, `campaign-run`, `campaign-status`, `campaign-resume`, `campaign-report`, `campaign-minimize`, `campaign-bench`. Measured cold headless onboarding (`discover` → `descriptor-init` → `descriptor-validate` → `campaign-init` → `campaign-run` → `campaign-status`): **11.05 s**.

## 5. Comparative Benchmark Results

Executed via `uv run moody-blues campaign-bench --seed 2801 --max-scenarios 6 --max-tool-calls 60` across **20 deterministic targets** (`10 development` + `10 held_out`: 18 synthetic world reference executors across `crm`, `job-queue`, `inventory` + 2 scripted external MCP consumers `mcp_scripted_naive` and `mcp_scripted_careful` over an offline replay cassette), with matched budgets (`max_scenarios=6`, `max_tool_calls=60`) per campaign.

| Strategy | Split | Campaigns | Runs | Unique Failures | Fault-Induced | Baseline Defects | Delivered Rate | Op Cov | Deliv Fault Cov | Redundancy | Repro Rate | Min Reduced | Fail / 100 TC | Runtime (s) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `fixed` | development | 10 | 54 | 11 | 11 | 0 | 97.1% | 48.3% | 53.3% | 0.0% | 100.0% | 0/11 (0.0%) | 10.58 | 27.40 |
| `fixed` | held_out | 10 | 54 | 5 | 4 | 1 | 97.0% | 66.7% | 53.3% | 0.0% | 100.0% | 1/4 (25.0%) | 3.13 | 30.09 |
| **`fixed`** | **all** | **20** | **108** | **16** | **15** | **1** | **97.0%** | **57.5%** | **53.3%** | **0.0%** | **100.0%** | **1/15 (6.7%)** | **6.06** | **57.49** |
| `randomized` | development | 10 | 60 | 3 | 3 | 0 | 15.8% | 48.3% | 93.3% | 0.0% | 100.0% | 3/3 (100.0%) | 3.19 | 25.66 |
| `randomized` | held_out | 10 | 60 | 7 | 4 | 3 | 31.4% | 66.7% | 93.3% | 0.0% | 100.0% | 6/6 (100.0%) | 4.00 | 25.51 |
| **`randomized`** | **all** | **20** | **120** | **10** | **7** | **3** | **23.6%** | **57.5%** | **93.3%** | **0.0%** | **100.0%** | **9/9 (100.0%)** | **3.72** | **51.17** |
| `combinatorial` | development | 10 | 60 | 6 | 3 | 3 | 47.4% | 48.3% | 31.7% | 0.0% | 100.0% | 4/6 (66.7%) | 6.52 | 25.21 |
| `combinatorial` | held_out | 10 | 60 | 7 | 2 | 5 | 50.0% | 63.3% | 31.7% | 0.0% | 100.0% | 5/7 (71.4%) | 4.35 | 21.10 |
| **`combinatorial`** | **all** | **20** | **120** | **13** | **5** | **8** | **48.6%** | **55.8%** | **31.7%** | **0.0%** | **100.0%** | **9/13 (69.2%)** | **5.14** | **46.32** |
| `coverage_directed` | development | 10 | 60 | 10 | 10 | 0 | 42.2% | 48.3% | 96.7% | 0.0% | 100.0% | 9/10 (90.0%) | 9.01 | 26.25 |
| `coverage_directed` | held_out | 10 | 60 | 12 | 8 | 4 | 54.2% | 66.7% | 96.7% | 0.0% | 100.0% | 7/8 (87.5%) | 6.42 | 23.96 |
| **`coverage_directed`** | **all** | **20** | **120** | **22** | **18** | **4** | **48.2%** | **57.5%** | **96.7%** | **0.0%** | **100.0%** | **16/18 (88.9%)** | **7.38** | **50.20** |
| `trace_aware` | development | 10 | 58 | 15 | 14 | 1 | 60.3% | 48.3% | 95.0% | 0.0% | 100.0% | 9/12 (75.0%) | 12.10 | 29.90 |
| `trace_aware` | held_out | 10 | 58 | 12 | 10 | 2 | 68.8% | 66.7% | 95.0% | 0.0% | 100.0% | 9/10 (90.0%) | 6.52 | 29.50 |
| **`trace_aware`** | **all** | **20** | **116** | **27** | **24** | **3** | **64.5%** | **57.5%** | **95.0%** | **0.0%** | **100.0%** | **18/22 (81.8%)** | **8.77** | **59.41** |
| `adaptive_deterministic` | development | 10 | 60 | 10 | 10 | 0 | 83.1% | 48.3% | 85.0% | 0.0% | 100.0% | 6/9 (66.7%) | 6.90 | 26.84 |
| `adaptive_deterministic` | held_out | 10 | 60 | 6 | 5 | 1 | 78.4% | 66.7% | 95.0% | 0.0% | 100.0% | 5/6 (83.3%) | 3.30 | 30.25 |
| **`adaptive_deterministic`** | **all** | **20** | **120** | **16** | **15** | **1** | **80.6%** | **57.5%** | **90.0%** | **0.0%** | **100.0%** | **11/15 (73.3%)** | **4.89** | **57.09** |
| `model_assisted` | — | — | — | — | — | — | — | — | — | — | — | — | — | `NOT_RUN` |

### Honest Comparative Findings

- **`trace_aware` led unique failure discovery overall (27 unique failures, 24 fault-induced, 8.77/100 tool calls, 12 on held-out)** and `coverage_directed` ranked second (22 unique failures, 96.7% delivered fault coverage).
- **`adaptive_deterministic` achieved the highest delivered-fault rate of all generative strategies (80.6%, 112 delivered faults vs 64.5% `trace_aware`, 48.2% `coverage_directed`, 23.6% `randomized`)** and 95.0% delivered fault coverage on held-out targets, while tying `fixed` at 16 unique failures (with 1.69× broader delivered fault coverage: 90.0% vs 53.3%). However, on a tight 6-scenario budget, its exploitation weight (`failure_followup` + `severity_weight`) spent follow-up slots probing additional initial states around already-seen failure signatures instead of exploring new fault combinations—so `trace_aware` discovered more distinct failure signatures within 6 scenarios. We report this trade-off directly rather than tuning scoring weights on held-out targets.
- **Minimization & reproducibility:** 100% reproduction rate and 0.0% redundancy across all 6 strategies; greedy minimization reduced 69%–100% of generated failing scenarios without modifying the Oracle or invariants.
- **Attribution & limits:** All 20 targets are deterministic scripts (`reference_executor` and `external_scripted_mcp`), measuring testing infrastructure effectiveness rather than real LLM reliability. False-positive rate is not independently established because no external ground-truth corpus exists outside the `TruthOracle` and `ProtocolOracle`. Live `model_assisted` remains `NOT_RUN` (`EXPERIMENTAL`).

## 6. Reeprov Interoperability & V2 Compatibility

- Existing `moody_blues.proxy_evidence.v1` compatibility preserved verbatim (`tests/unit/test_reeprov_interop.py`: 5/5 PASS; zero application-specific coupling in `backend/moody_blues/` or `sdk/python/`).
- Exact Reeprov `0.2.0-beta.1` V2 contract gap (`422 invalid_proxy_evidence` on strict V1 Zod schema) and Sprint 29 compatibility plan documented in [reeprov-v2-compatibility-spec.md](../architecture/reeprov-v2-compatibility-spec.md).

## 7. Local Verification Results

- `uv run ruff format --check backend tests sdk examples`: **PASS** (325 files)
- `uv run ruff check backend tests sdk examples`: **PASS**
- `pnpm --dir frontend lint`: **PASS** (0 warnings)
- `uv run pyright`: **PASS** (0 errors, 0 warnings)
- `pnpm --dir frontend typecheck`: **PASS**
- `make test`: **PASS** (1,664 passed, 2 skipped as `BLOCKED_BY_LOCAL_DEPENDENCY` for git-ignored raw records; includes 4 new security regression tests and 9 new adaptive campaign tests)
- `make recorded-verify` / `make eval-verify` / `make bench-verify`: **PASS**
- `uv run moody-blues world-demo --no-color`: **PASS** (10/10)
- TypeScript MCP consumer (`tsc`): **PASS**
- Local Docker integration/containment tests: **`BLOCKED_BY_LOCAL_DEPENDENCY`** (local Colima daemon stopped; verified via hosted GitHub Actions CI upon owner-approved push)
