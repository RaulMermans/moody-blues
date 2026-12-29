# Reeprov V2 & Campaign Evidence Compatibility Specification

- **Status:** Proposed compatibility contract for Sprint 29 (Moody Blues) + separately authorized Reeprov intake task
- **Baseline verified:** Reeprov `0.2.0-beta.1` (commit `afeccdf`, verified live in Sprint 27 against `POST /api/v1/projects/:id/evidence/moody-blues`)
- **Non-coupling guarantee:** Moody Blues remains 100% standalone without Reeprov and does not duplicate Reeprov's baseline, regression-gate, or release-decision engine.

## 1. Current Verified V1 Interoperability (Preserved)

Moody Blues preserves `moody_blues.proxy_evidence.v1` verbatim for existing Reeprov `0.2.0-beta.1` ingestion:

| Capability | V1 Status on Reeprov `0.2.0-beta.1` | Notes |
|---|---|---|
| `PASS`, `VIOLATION`, `INCONCLUSIVE` bundles | `PASS` (HTTP `201`) | Ingested as `external_evidence` with `protocol_oracle` attribution |
| Redaction & `contains_unredacted_payloads: false` | `PASS` | Raw cassettes & unredacted ledgers rejected locally and remotely |
| Duplicate submission handling | `PASS` | Idempotent/safe rejection on duplicate bundle IDs |
| Credential restrictions & no-redirect HTTP push | `PASS` | `proxy-push` never follows redirects or prints auth tokens |
| Default `proxy-export` / `build_auto_bundle` | `PASS` | Automatically emits `v1` whenever no Sprint 26+ V2-only features are used |

## 2. Exact Contract Gap Identified Against Reeprov `0.2.0-beta.1`

Reeprov `0.2.0-beta.1` validates `moody_blues.proxy_evidence.v1` using a strict Zod object schema (`z.strictObject`). When Moody Blues submits a `moody_blues.proxy_evidence.v2` bundle or includes Sprint 26–28 metadata, Reeprov returns HTTP **`422 invalid_proxy_evidence`** for the following exact fields:

| Feature | Moody Blues Contract | Why Reeprov `0.2.0-beta.1` Rejects It |
|---|---|---|
| Schema discriminator | `schema_version: "moody_blues.proxy_evidence.v2"` | Literal check allows only `"moody_blues.proxy_evidence.v1"` |
| Sprint 26 composable fault kinds | `interrupted_workflow`, `partial_completion` | V1 fault-kind enum covers only the original 6 kinds (`phantom_failure`, `phantom_success`, `stale_read`, `tool_error`, `permission_denied`, `prompt_injection`) |
| Extended fault schedule fields | `span > 1`, `trigger_condition` | Not present in V1 strict object schema |
| Replay fidelity metadata | `replay_upstream_error`, `upstream_error_count`, `replay_fidelity` | Not present in V1 strict object schema |
| Generated scenario metadata | `scenario_metadata` (`generator_id`, `seed`, `scenario_spec_sha256`, `environment_fingerprint`) | Not present in V1 strict object schema |
| Campaign-level bundle | `moody_blues.campaign_export.v1` (`CampaignEvidenceExport`) | No campaign-level intake endpoint exists in Reeprov `0.2.0-beta.1` |

**Non-downgrade rule (Sprint 28 Section 14):** Moody Blues must **never** silently strip V2 fault kinds, replay uncertainty metadata, or scenario fingerprints just to force a `201` against a V1 receiver—doing so would misrepresent what fault actually ran or hide replay uncertainty.

## 3. Proposed V2 & Campaign Compatibility Strategy (Sprint 29)

### A. Proxy Evidence V2 (`moody_blues.proxy_evidence.v2`)

External receivers upgrading from V1 to V2 should accept a discriminated union on `schema_version`:
1. Keep `moody_blues.proxy_evidence.v1` accepted unchanged (full backward compatibility).
2. Add `moody_blues.proxy_evidence.v2` accepting:
   - Extended fault kinds (`interrupted_workflow`, `partial_completion`, latency metadata).
   - `replay_fidelity` (`exact_match`, `argument_mismatch`, `missing_cassette_answer`, `upstream_exception_replayed`) and `upstream_error_count`.
   - Optional `scenario_metadata` (`generator_id`, `generator_version`, `seed`, `scenario_spec_sha256`, `environment_fingerprint`).
   - Explicit `verification_authority` (`simulated_replay_outcome` vs `observed_protocol_behavior`) so receivers never conflate a ProtocolOracle `PASS` with authoritative business-state proof.
3. Preserve all V1 security invariants: reject `contains_unredacted_payloads !== false`, reject raw cassettes, enforce payload byte limits, and require authenticated ingestion.

### B. Campaign Evidence Export (`moody_blues.campaign_export.v1`)

For Sprint 29 external interoperability, Moody Blues exports self-contained, redacted `moody_blues.campaign_export.v1` JSON bundles containing:
- `campaign_id`, `campaign_spec_sha256`, `exported_at_utc`, `contains_unredacted_payloads: false`
- `report` (`moody_blues.campaign_report.v1`): full coverage breakdown, PASS/VIOLATION/INCONCLUSIVE counts, delivered vs scheduled fault counts, unique failure signatures (`fault_induced` vs `agent_defect`), reproduction rate, unexplored conditions, and uncertainty notes.
- `selection_audit`: full list of `SelectionDecision` entries with `SelectionScoreBreakdown` and `triggered_by_run_id`.
- `attributions`: `CausalAttributionReport` entries with explicit non-proof causality disclaimers.
- `minimizations`: `MinimizationReport` entries referencing minimized scenario fingerprints while preserving original evidence.

### C. Recommended Migration Path

- **Today (Sprint 28):** Continue pushing single-run V1-compatible proxy runs via `moody-blues proxy-push` to Reeprov `0.2.0-beta.1`. Retain `moody_blues.proxy_evidence.v2` and `moody_blues.campaign_export.v1` as versioned JSON artifacts with explicit schema validation and integrity hashes.
- **Sprint 29 (Moody Blues):** Add signed/hash-chained campaign export manifests, capability negotiation (`Accept` / schema capability check before push), and documented JSON Schema files published in `docs/contracts/`.
- **Separate Reeprov Task (owner-authorized):** Add `moody_blues.proxy_evidence.v2` and optional `moody_blues.campaign_export.v1` ingestion schemas to Reeprov while preserving strict rejection of raw cassettes and unredacted payloads.
