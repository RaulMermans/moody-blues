# ADR 0026 — Execution Guarantees, Transactional Campaign State, Cryptographic Attribution & External Interoperability

- **Status:** Accepted
- **Date:** 2026-12-29
- **Sprint:** 29
- **Extends:** ADR 0022–0025

## Context

Repository review following Sprint 28 identified four correctness and trust gaps that had to be resolved before release qualification:

1. **Execution budget overspend & silent discards:** `_run_parallel_batch` launched all workers in a wave before checking `max_tool_calls`, allowed concurrent workers to overspend the shared remaining budget, and broke out of result recording after work had already executed. Follow-up attribution and minimization probes were not reserved against campaign-wide execution limits.
2. **Crash-recovery window & concurrent resume races:** Removing `inflight.json` before `runs/<run_id>.json` and `state.json` were durably committed created a window where completed runs could vanish on crash. Concurrent `campaign-resume` invocations could also double-execute the same campaign directory.
3. **External MCP proxy path leakage:** `MOODY_PROXY_CMD` previously passed `--ledger`, `--fault-plan`, `--replay`, and `--target` directly in the child environment, exposing trusted host paths to the external consumer.
4. **Coverage over-counting & unsigned exports:** Multi-fault runs credited all scheduled fault kinds whenever `delivered_faults > 0`, MCP campaign traces used `faults_delivered.keys()` instead of actual observed tool calls, and exported campaign evidence lacked cryptographic producer attribution (`TD-12`), offline verification, published JSON Schemas, and capability-negotiated external delivery.

## Decision

### 1. Pre-Reserved Campaign Budget Ledger (`backend/moody_blues/campaigns/budget.py`)
- Introduced a thread-safe `CampaignBudgetLedger` enforcing `max_scenarios`, `max_executions`, `max_tool_calls`, `max_wall_seconds`, `max_model_calls`, `max_reproduction_attempts`, `max_investigation_probes`, `max_minimization_attempts`, and advisory `max_inference_cost_usd`.
- Before scheduling any sequential, parallel, reproduction, attribution, or minimization execution, the ledger reserves an exclusive tool-call slice and clamps the scenario's `execution_boundaries` (hard-enforced on synthetic world reference executors via `_CappedGatewayProxy` and on external `mb-agent/1` agents via `AdapterLimits`).
- Parallel waves reserve non-overlapping slices (`sum(slices) <= remaining_tool_calls`) and persist every executed run unconditionally—never discarding already-executed work.
- Every `BudgetAccountingSnapshot` explicitly classifies each limit as `enforced_hard`, `post_call_accounted` (host MCP consumers), or `advisory_estimate` (`max_inference_cost_usd`).

### 2. Transactional Campaign Store & Exclusive Locking (`backend/moody_blues/campaigns/store.py`)
- Added non-blocking `fcntl.flock` exclusive locking on `.campaign.lock` (`CampaignLockError` on concurrent resume).
- Persists every phase in an `fsync`'d hash-chained `journal.jsonl`: `intent_recorded` → `evidence_committed` → `checkpoint_committed` → `inflight_cleared`.
- Per-run `inflight/<run_id>.json` markers are removed **only after** both `runs/<run_id>.json` and `state.json` are atomically written (`fsync` + `os.replace` + parent-dir `fsync`).
- Recovery replays valid orphaned evidence into `state.runs` and budget accounting, marks unfinished intents `interrupted` without silently re-executing them, quarantines corrupt partial temp files, and appends `RecoveryEventRecord` entries to `state.recovery_history`.
- Guarantees are explicitly scoped to POSIX process crashes (`fsync` + atomic rename); physical power-loss durability is not claimed without storage-hardware testing.

### 3. External MCP Trust Models & Opaque Supervisor Relay (`mcp_proxy/stdio_relay.py`)
- Separated execution into explicit `TrustModel` labels: `trusted_world_engine`, `isolated_sandbox` (Docker sandboxed `mb-agent/1`), and `trusted_operator_host` (external host MCP consumer).
- The trusted parent spawns `moody-blues proxy` directly behind a `0600` AF_UNIX socket (`SupervisorProxyBridge`) guarded by a single-use random session nonce. `MOODY_PROXY_CMD` contains only `[python, -m, moody_blues.mcp_proxy.stdio_relay, --sock, <relay.sock>, --token, <nonce>]`—never `--ledger`, `--fault-plan`, `--replay`, or `--target`.
- Explicit documentation states that `trusted_operator_host` provides accidental-leak hardening, **not** hostile-code containment against a same-UID host process.

### 4. Observed-Only Coverage Accounting
- `GeneratedRunEvidence`, `GeneratedMcpRunEvidence`, `CampaignRunRecord`, and `CampaignReport` track `scheduled_fault_rules`, `delivered_fault_rules`, `delivered_fault_events`, `delivered_fault_kinds`, `executed_operations`, and `incomplete_observations` strictly from observed runtime traces and MCP proxy ledgers (`session.calls`).

### 5. Canonical Serialization, Ed25519 Signing, Offline Verification & Delivery (`backend/moody_blues/evidence/`)
- Standardized `mb-jcs-v1` canonical UTF-8 JSON (Unicode NFC, sorted keys, no NaN/Inf, IEEE-754 JS-safe integers `±(2^53 - 1)`).
- Implemented Ed25519 producer keypairs (`0600` private PEM, `mbk_<16-hex>` key IDs), `TrustedKeyRing` rotation and explicit revocation, `SignedEvidenceManifest` (`moody_blues.signed_manifest.v1`), and read-only offline `campaign-verify` (`moody_blues.verification_result.v1`) with documented exit codes (`0, 3, 4, 5, 6, 7, 8`).
- Published 15 Draft 2020-12 JSON Schema artifacts in `docs/contracts/` with drift-detection tests.
- Added generic capability-negotiated HTTP delivery (`ReceiverCapabilities`, `evidence-deliver`) enforcing explicit destination authorization, no redirects, no silent semantic downgrades, idempotency keys, and `uncertain` network-failure classification.
- Added least-privilege read-only `GET /campaigns`, `GET /campaigns/{id}`, `GET /campaigns/{id}/verify` and a minimal Next.js Campaign Viewer (`/campaigns`, `/campaigns/[id]`) with zero aggregate reliability scores.

## Consequences

- **Positive:** Parallel campaigns cannot overspend tool budgets or drop completed evidence; interrupted runs recover deterministically across all 8 write windows; external consumers can validate Moody Blues evidence offline in any language via JSON Schemas and Ed25519 keys.
- **Trade-offs:** `trace_aware` is now the default campaign strategy based on Sprint 28 empirical evidence; `adaptive_deterministic` remains selectable with novelty-balanced exploration scoring evaluated on a fresh preregistered seed (`2901`).
- **Scope boundary:** Reeprov `0.2.0-beta.1` remains V1-only; V2 and campaign ingestion in Reeprov require a separate owner-authorized task.
