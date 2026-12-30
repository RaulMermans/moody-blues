# Sprint 29 — Evidence Integrity, Execution Guarantees & External Interoperability

- **Date:** 2026-12-29
- **Branch:** `sprint/29-evidence-integrity-and-interop`
- **Start commit:** `cb13f7b` (`main`, Sprint 28 merge PR #41; hosted CI run `52603319538` 6/6 `PASS`)
- **Verdict:** `SPRINT_29_PARTIALLY_QUALIFIED` *(pending owner-approved push and hosted CI verification on final commit)*
- **Independent Dimension Verdicts:**
  - Budget enforcement: **QUALIFIED locally** (hard-enforced on world/external targets; `post_call_accounted` on host MCP; `advisory_estimate` on inference cost)
  - Transactional crash recovery: **QUALIFIED locally** (all 8 POSIX process-crash windows verified; physical power-loss durability not claimed)
  - External MCP trust boundary: **QUALIFIED locally** (`trusted_operator_host` with opaque AF_UNIX `SupervisorProxyBridge`; explicitly distinguished from `isolated_sandbox`)
  - Cryptographic evidence integrity & offline verification: **QUALIFIED locally** (`mb-jcs-v1` + Ed25519 + key rotation/revocation + `campaign-verify` exit codes `0–8` + 15 published JSON Schemas)
  - External interoperability: **V1 Reeprov `0.2.0-beta.1` QUALIFIED live HTTP**; **generic capability-negotiated delivery QUALIFIED against reference HTTP receiver**; **V2 / campaign intake on Reeprov `0.2.0-beta.1` NOT SUPPORTED (HTTP 422, separate Reeprov task required)**
  - Model-assisted Investigator maturity: **`NOT_RUN` / `EXPERIMENTAL`**

## 1. Execution Budget Corrections (`TD-28`)

Implemented thread-safe pre-reserved `CampaignBudgetLedger` (`backend/moody_blues/campaigns/budget.py`) covering `max_scenarios`, `max_executions`, `max_tool_calls`, `max_wall_seconds`, `max_model_calls`, `max_reproduction_attempts`, `max_investigation_probes`, `max_minimization_attempts`, `concurrency_limit`, and advisory `max_inference_cost_usd`.

- Parallel waves reserve exclusive non-overlapping tool-call slices (`sum(slices) <= remaining_tool_calls`) and clamp `execution_boundaries.max_tool_calls` (hard-enforced on world reference scripts via `_CappedGatewayProxy` and on external `mb-agent/1` targets via `AdapterLimits`).
- Every execution that started is settled and persisted unconditionally—zero silently discarded runs.
- `BudgetAccountingSnapshot.enforcement_levels` explicitly classifies every limit (`enforced_hard`, `post_call_accounted`, `advisory_estimate`).

## 2. Transactional Campaign Persistence & 8-Point Crash Campaign (`TD-29`)

Implemented `TransactionalCampaignStore` (`backend/moody_blues/campaigns/store.py`):
- Non-blocking `fcntl.flock` exclusive lock (`.campaign.lock`) raising `CampaignLockError` on concurrent resume attempts.
- `fsync`-backed atomic writes (`os.replace` + parent directory `fsync`) and hash-chained `journal.jsonl`: `intent_recorded` → `evidence_committed` → `checkpoint_committed` → `inflight_cleared`.
- Verified across all 8 crash windows in `tests/unit/test_sprint29_budgets_and_crash.py`:
  1. Before intent
  2. After intent, before execution (`marked_interrupted`)
  3. After execution, before evidence persistence (`marked_interrupted`)
  4. During evidence persistence (`replayed_orphaned_evidence` / quarantine of partial `.tmp`)
  5. After evidence persistence, before checkpoint (`replayed_orphaned_evidence` — zero lost runs)
  6. After checkpoint, before clearing inflight (`cleared_stale_inflight` — zero duplicates)
  7. During follow-up attribution/minimization probe (`marked_interrupted`, parent preserved)
  8. During concurrent parallel wave (`replayed_orphaned_evidence` + clean reconciliation)

## 3. External MCP Trust Boundary (`TD-30`)

Implemented opaque AF_UNIX `SupervisorProxyBridge` (`backend/moody_blues/mcp_proxy/stdio_relay.py`):
- The trusted parent spawns and owns `moody-blues proxy` directly, keeping `--ledger`, `--fault-plan`, `--replay`, and `--target` out of `MOODY_PROXY_CMD` and child env.
- External consumers receive only `[python, -m, moody_blues.mcp_proxy.stdio_relay, --sock, <relay.sock>, --token, <one_time_nonce>]` and are explicitly labeled `trust_model="trusted_operator_host"` (accidental-leak hardening, never claimed as hostile-code containment).
- Verified across Python, TypeScript/Node, PydanticAI `2.85.0`, and an adversarial snooping consumer test (`test_opaque_mcp_relay_hides_ledger_fault_plan_and_cassette_paths`).

## 4. Coverage Accounting Correction (`TD-31`)

Fixed two Sprint 28 accounting bugs without altering historical Sprint 28 reports:
- Multi-fault scenarios previously credited all scheduled fault kinds whenever `delivered_faults > 0`; now `delivered_fault_rules`, `delivered_fault_kinds`, and `delivered_fault_events` are derived strictly from observed traces and MCP proxy ledger calls.
- MCP campaign `executed_operations` previously used `faults_delivered.keys()`; now derived strictly from observed `session.calls[*].tool_name`.
- **Correction note on Sprint 28 `seed=2801` report:** Because of the multi-fault over-counting bug, Sprint 28's reported `dl_cov` (`90.0%–96.7%`) and `op_cov` (`57.5%`) overstated observed delivery in multi-fault and MCP runs. Under corrected accounting on fresh preregistered `seed=2901`, true observed `dl_cov` is `75.0%–78.3%` and `op_cov` is `55.0%`.

## 5. Cryptographic Signing, Offline Verification, Public Schemas & Delivery (`TD-12`)

- `mb-jcs-v1` canonical UTF-8 JSON (`backend/moody_blues/evidence/canonical.py`), Ed25519 producer signing/rotation/revocation (`signing.py`), and read-only offline `campaign-verify` (`verify.py`) with exit codes `0, 3, 4, 5, 6, 7, 8`.
- Published 15 Draft 2020-12 JSON Schemas in `docs/contracts/` with automated drift & independent `jsonschema` validation tests.
- Generic capability-negotiated HTTP delivery (`evidence-deliver`, `ReceiverCapabilities`) qualified against an HTTP reference receiver (capability discovery, `201` delivery, `409` duplicate, silent-downgrade refusal, `302` redirect refusal, unauthorized origin refusal, raw cassette refusal).
- Added least-privilege read-only `GET /campaigns`, `GET /campaigns/{id}`, `GET /campaigns/{id}/verify` and minimal Next.js Campaign Viewer (`/campaigns`, `/campaigns/[id]`).

## 6. Live HTTP Reeprov `0.2.0-beta.1` (`afeccdf`) Regression Results

Executed against a disposable local `Reeprov 0.2.0-beta.1` (`afeccdf`) server (`POST /api/v1/traces`):

| Case | Method | Observed Result | Status |
|---|---|---|---|
| V1 `PASS` bundle | `moody-blues proxy-push` | HTTP `201` (`mbp_s29-interop-proj_c9ed96902f0c4fdd`, 4,092 B) | **PASS** |
| V1 `VIOLATION` bundle | HTTP `POST /api/v1/traces` | HTTP `201` (`mbp_s29-interop-proj_c5dacadfa33740af`) | **PASS** |
| V1 `INCONCLUSIVE` bundle | HTTP `POST /api/v1/traces` | HTTP `201` (`mbp_s29-interop-proj_9f459c5173bb48bf`) | **PASS** |
| V1 duplicate `PASS` | HTTP `POST /api/v1/traces` | HTTP `200` idempotent match | **PASS** |
| Raw cassette push | `moody-blues proxy-push` | Exit `2` refused locally (zero network traffic) | **PASS** |
| `moody_blues.proxy_evidence.v2` | HTTP `POST /api/v1/traces` | HTTP `422 invalid_proxy_evidence` (`schema_version`) | **NOT SUPPORTED BY REEPROV 0.2.0-beta.1** |
| `moody_blues.campaign_export.v1` | HTTP `POST /api/v1/traces` | HTTP `422 invalid_proxy_evidence` (`schema_version`) | **NOT SUPPORTED BY REEPROV 0.2.0-beta.1** |
| `moody_blues.signed_manifest.v1` | HTTP `POST /api/v1/traces` | HTTP `422 invalid_proxy_evidence` (`schema_version`) | **NOT SUPPORTED BY REEPROV 0.2.0-beta.1** |

## 7. Fresh Preregistered Comparative Benchmark (`seed=2901`, Corrected Accounting)

Executed via `uv run moody-blues campaign-bench --seed 2901 --max-scenarios 6 --max-tool-calls 60` across 20 deterministic targets (18 world reference executors + 2 external MCP consumers):

| Strategy | Split | Runs | Unique Failures | Fault-Induced | Baseline | Deliv Rate | Op Cov | Deliv Fault Cov | Repro | Min Reduced | Fail/100 TC | Sec |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `fixed` | all (dev / held) | 108 | **16** (11 / 5) | 15 | 1 | 97.0% | 55.0% | 53.3% | 100% | 1/15 (6.7%) | 6.06 | 33.07 |
| `randomized` | all (dev / held) | 120 | **16** (9 / 7) | 15 | 1 | 47.4% | 55.0% | 75.0% | 100% | 15/15 (100%) | 5.18 | 32.49 |
| `combinatorial` | all (dev / held) | 120 | **15** (6 / 9) | 6 | 9 | 51.4% | 55.0% | 37.5% | 100% | 10/14 (71.4%) | 5.70 | 39.29 |
| `coverage_directed` | all (dev / held) | 120 | **22** (12 / 10) | 17 | 5 | 50.0% | 55.0% | 76.7% | 100% | 18/18 (100%) | 7.10 | 46.72 |
| **`trace_aware` (default)** | **all (dev / held)** | **120** | **25 (14 / 11)** | **20** | **5** | **65.2%** | **55.0%** | **78.3%** | **100%** | **18/20 (90.0%)** | **7.65** | **36.63** |
| `adaptive_deterministic` | all (dev / held) | 120 | **21** (12 / 9) | 18 | 3 | **73.6%** | 55.0% | **78.3%** | 100% | 16/19 (84.2%) | 6.21 | 37.74 |
| `model_assisted` | — | — | — | — | — | — | — | — | — | — | — | `NOT_RUN` |

- Novelty-balanced `adaptive_deterministic` improved from 16 → **21 unique failures** (18 fault-induced, 9 held-out) while maintaining the highest generative delivered-fault rate (**73.6%**) and tying #1 in delivered fault coverage (**78.3%**).
- **`trace_aware` remains the recommended default** (25 unique failures, 20 fault-induced, 7.65 failures/100 tool calls, 11 held-out).
