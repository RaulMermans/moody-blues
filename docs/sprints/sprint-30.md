# Sprint 30 — Final Release Qualification & Developer Adoption

- **Date:** 2026-12-30
- **Start commit:** `26d7c90` (`origin/main`, Merge PR #42 — Sprint 29, 6/6 hosted CI run `52678543500`)
- **Branch:** `sprint/30-final-release-qualification`
- **Overall Verdict (pre-PR hosted CI):** `SPRINT_30_ENGINEERING_QUALIFIED_EXTERNAL_VALIDATION_PENDING`
  *(Engineering RC qualification complete pending final PR hosted CI; public release remains gated on external human acceptance, independent third-party security review, `TD-01` owner confirmation, and explicit publication approval.)*

## 1. Independent Dimension Verdicts

| Dimension | Verdict | Evidence |
|---|---|---|
| **Engineering** | **QUALIFIED** *(pending PR hosted CI)* | All 4 Sprint 29 security defects resolved, 10 real OS `SIGKILL` crash boundaries verified, 17 public JSON Schemas frozen, full backend + frontend + Playwright + axe suites green |
| **Distribution** | **QUALIFIED (Local RC)** | Backend wheel (`627.5 KiB`), sdist (`496.0 KiB`), SDK wheel (`9.5 KiB`), sdist (`7.4 KiB`) built and verified in clean external venv outside repo; caught & fixed two real packaging bugs (`httpx`→`httpx2`, macOS `AF_UNIX` 104-byte path) |
| **Security** | **INTERNALLY_QUALIFIED / INDEPENDENT_REVIEW_PENDING** | Internal adversarial tests & Playwright auth/integrity checks pass; [security-dossier.md](../security/security-dossier.md) prepared; independent third-party review `NOT_RUN`; `TD-01` (`OWNER_CONFIRMATION_REQUIRED`) open |
| **Evidence Integrity** | **QUALIFIED** | `mb-jcs-v2` RFC 8785-aligned canonicalization verified byte-for-byte against Node.js `v20.20.0`; `mb-jcs-v1` backward verification preserved; atomic `verify_and_load_campaign_bundle` prevents signed/displayed mismatch; strict delivery validation blocks tampered cassettes & unredacted secrets |
| **External Connectivity** | **QUALIFIED (Documented Boundaries)** | Clean-install 20-step lifecycle, Python SDK (`mb-agent/1`), Python & Node.js/TS MCP consumers, real `pydantic-ai 2.85.0` consumer, opaque `AF_UNIX` relay (`trusted_operator_host`), generic HTTP delivery, and `Reeprov 0.2.0-beta.1` V1 preserved; Reeprov V2 intake remains unsupported by Reeprov (`HTTP 422`) |
| **Real-Model Effectiveness** | **NOT_RUN / EXPERIMENTAL** | No live paid inference invoked; Model-Assisted Investigator remains `EXPERIMENTAL`; `trace_aware` remains the recommended deterministic default |
| **Independent Developer Adoption** | **PENDING** | Mandatory independent human acceptance protocol ([independent-acceptance.md](../testing/independent-acceptance.md)) has not yet been executed; zero fabricated participants or metrics |
| **Publication** | **NOT_PUBLISHED** | No packages, container images, or GitHub releases published; awaiting owner approval & external gates |

## 2. Mandatory Sprint 29 Security Corrections (§3.1–§3.4)

1. **§3.1 Evidence delivery validation (`backend/moody_blues/evidence/delivery.py`):** Replaced flag-only check with `validate_deliverable_artifact`: hard 100 MiB size cap, `parse_json_strict` (duplicate keys, NFC collisions, depth ≤ 64), recursive prohibited raw-recording/private-key inspection even when `contains_unredacted_payloads=false`, strict Pydantic schema validation, pattern-based secret inspection (with documented limitations), and pre-delivery `SignedEvidenceManifest` verification (`--keyring` added to `evidence-deliver`).
2. **§3.2 Signed vs. displayed evidence consistency (`verify.py`, `api/routes/campaigns.py`, Campaign Viewer):** Introduced `verify_and_load_campaign_bundle` parsing `CampaignEvidenceExport` from the exact SHA-256-verified bytes referenced by `manifest.json`; rejects duplicate `campaign_export` entries, duplicate artifact paths, directory-vs-manifest/export `campaign_id` mismatch, and altered `campaign_spec_sha256` / config fingerprints. Corrupted bundles fail closed (`EVIDENCE_INTEGRITY`), and invalid/revoked signatures render a `role="alert"` failure banner.
3. **§3.3 Campaign API authorization (`config.py`, `api/auth.py`, `api/routes/campaigns.py`):** Added `CampaignAccessGate` with fail-closed defaults separating `public_demo` (`public_campaigns_dir`), scoped read-only `campaign_reader` (`MOODY_CAMPAIGN_READER_TOKEN` + `MOODY_CAMPAIGN_READER_SCOPES`, refused on `/operator/*`), and `operator` (`MOODY_OPERATOR_TOKEN`, passed server-to-server via HttpOnly cookie).
4. **§3.4 Canonical serialization (`evidence/canonical.py`, `signing.py`):** Added `mb-jcs-v2` with exact ECMA-262 / RFC 8785 §3.2.2.3 number formatting (`-0.0` → `0`, `1.0` → `1`), RFC 8785 §3.2.3 UTF-16 code-unit sorting, JS-safe integer bounds, and strict duplicate-key & Unicode NFC-collision rejection; verified byte-for-byte against Node.js `v20.20.0`. Preserved `mb-jcs-v1` verification for historical signatures and explicitly documented its non-RFC-8785 differences.

## 3. Real OS `SIGKILL` Crash Qualification & Resource Boundaries (§4 & §5)

- **Simulated vs. real process crash vs. power-loss:** Reported separately. Sprint 29 tested simulated exceptions; Sprint 30 (`tests/unit/test_sprint30_process_crash_and_boundaries.py`) spawns real OS child processes terminated with uncatchable `signal.SIGKILL` (`rc = -9`) across all 10 persistence boundaries (including mid-write `during_evidence_persist`, concurrent execution, follow-up minimization, and crash-during-resumption), plus a real two-process `fcntl.flock` race and corrupt-file quarantine. Hardware power-loss durability is **not** claimed.
- **Two real durability bugs found & fixed:** (1) `during_evidence_persist` previously fired after `os.replace` instead of mid-write; now interrupts before rename leaving a partial `.tmp` file that recovery quarantines. (2) `TransactionalCampaignStore.recover()` now scans and quarantines corrupted/truncated `runs/*.json` files.
- **All 10 resource limits & cancellation:** Verified (`max_scenarios`, `max_executions`, `max_tool_calls`, `max_wall_seconds`, `concurrency_limit`, `max_model_calls`, `max_reproduction_attempts`, `max_investigation_probes`, `max_minimization_attempts`, and `cancel` event cleanup).

## 4. Clean Distribution Bugs Caught & Fixed (§7 & §9)

Testing the built wheel in an isolated external venv caught two real release-blocking defects:
1. `backend/moody_blues/evidence/delivery.py` imported dev-only `httpx` instead of declared runtime `httpx2` → fixed + AST regression guard in `tests/unit/test_distribution.py`.
2. `backend/moody_blues/mcp_proxy/stdio_relay.py` raised `OSError: AF_UNIX path too long` on macOS when `$TMPDIR` exceeded the 104-byte `sun_path` limit → fixed with an owner-only (`0700`) short socket directory fallback cleaned up on `close()`.

## 5. Campaign Viewer Qualification (§13)

`frontend/e2e/campaigns.spec.ts` (4/4 PASS against real FastAPI backend + production Next.js build):
- Public demo overview, private campaign hiding, keyboard navigation (`Tab`/`Enter`), zero `@axe-core/playwright` violations.
- Signed detail with verified failure signatures, reproduction, minimized scenarios, signer attribution, responsive 390px viewport (zero horizontal overflow), zero axe violations.
- Unsigned, invalid-signature (`role="alert"` banner), and corrupted/replaced export (`FailurePanel` `data-kind="integrity"`).
- Private campaign fail-closed (`data-kind="unauthorized"`), real `/operator` HttpOnly cookie login, zero token leakage to DOM, and `not_found` handling.

## 6. Explicit List of Unverified / Pending Capabilities

- Independent third-party security review (`NOT_RUN`).
- Independent human developer acceptance test (`TD-02`, `PENDING`).
- Owner confirmation of historical Vultr credential rotation (`TD-01`, `OWNER_CONFIRMATION_REQUIRED`).
- Live paid model-assisted Investigator evaluation (`NOT_RUN`; Investigator remains `EXPERIMENTAL`).
- Hardware power-loss storage durability (`NOT_RUN`).
- Linux ARM64, macOS Intel, Windows/WSL2, and gVisor/Kata sandbox isolation (`NOT_VERIFIED` / `UNSUPPORTED`).
- Reeprov V2 / `campaign_export.v1` / `signed_manifest.v1` intake (`UNSUPPORTED` by Reeprov `0.2.0-beta.1`, `HTTP 422`; requires a separately authorized Reeprov task).
- Next.js `16.4.4` → `16.4.x` security advisory upgrade before public hosted deployment.
