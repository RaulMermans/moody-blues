# Security Dossier — Moody Blues v0.1.0 Release Candidate

_Prepared in Sprint 30 (2026-12-30) for independent security review. This document distinguishes
**internal adversarial testing** (executed by automated regression suites in this repository) from
**independent third-party security review** (`NOT_RUN` — required before general public release)._

## 1. Security Boundaries & Trust Models

| Surface | Trust Model Label | Enforced Controls | Explicit Limitations |
|---|---|---|---|
| World Engine (`crm`, `job-queue`, `inventory`) | `trusted_world_engine` | Hand-registered in `world/registry.py`; no dynamic imports or uploads; agents hold `ToolPort` only; Truth Oracle reads `ReadOnlyWorldView` only | Synthetic environments only; does not represent arbitrary production APIs |
| External Python SDK agents (`mb-agent/1`) | `isolated_sandbox` | Docker container (`--network=none`, read-only rootfs, cap-drop ALL, PIDs/RAM/CPU/wall limits, digest-pinned image, no host env or Docker socket) | Shares host Linux kernel (`runc`); gVisor/Kata not evaluated (`TD-11`) |
| External MCP consumers (`scenario-run` / `campaign-run`) | `trusted_operator_host` | Minimal `SAFE_BASE_ENV_KEYS` allowlist; opaque `AF_UNIX` `SupervisorProxyBridge` hiding `--ledger`, `--fault-plan`, `--replay`, `--target` (with `0700` short-path fallback for macOS 104-byte `sun_path`); 256 KiB output & 8 KiB claim caps; `start_new_session` + `os.killpg` cleanup | Runs under the operator's host OS identity; **NOT hostile-code containment** |
| Offline MCP replay | `trusted_operator_host` (offline) | Zero outbound network sockets opened; schema validation before lookup; replay fidelity & duplicate-write uncertainty recorded | Replay does not isolate a malicious host-side consumer process |
| Live MCP fault injection | Explicitly authorized test env only | Requires `--allow-live-faults --authorized-env <non-prod>`; refuses prod hostnames/labels and unconfirmed/unknown tool mutations | Hostname screening prevents accidental misuse; it is not cryptographic proof of environment isolation |

## 2. Sprint 30 Mandatory Security Corrections (Verified)

1. **Evidence delivery pre-egress validation (`backend/moody_blues/evidence/delivery.py`):**
   - Refuses files exceeding `HARD_MAX_ARTIFACT_BYTES` (100 MiB) before parsing.
   - Enforces `parse_json_strict` (rejects duplicate JSON keys, Unicode NFC key collisions, non-finite numbers, nesting depth > 64).
   - Never trusts `contains_unredacted_payloads=false` alone: recursively inspects for prohibited cassette/recording/private-key structures (`cassette_id`, `raw_recordings`, `upstream_raw_response`, `unredacted_payload`, `private_key*`, PEM private key blocks, cassette `interactions` shapes).
   - Strictly validates against the declared Pydantic contract (`ProxyEvidenceBundle`, `ProxyEvidenceBundleV2`, `CampaignEvidenceExport`, `SignedEvidenceManifest`) — rejects mislabeled or unknown schemas.
   - Applies pattern-based secret inspection (`redact_text`) as defense-in-depth. **Documented limitation:** pattern-based detection catches known credential prefixes/formats (Bearer tokens, API key prefixes, PEM blocks, basic-auth URLs) but cannot guarantee catching every arbitrary or custom secret format.
   - Separates `SignedEvidenceManifest` from plain exports: manifests undergo full referenced-artifact hash + signature validation via `verify_campaign_bundle` before egress; receivers with `require_signed_manifest=true` reject unsigned or unverified artifacts.
2. **Signed evidence vs. displayed evidence consistency (`verify.py`, `api/routes/campaigns.py`, Campaign Viewer):**
   - `verify_and_load_campaign_bundle` parses `CampaignEvidenceExport` from the **exact raw bytes** whose SHA-256 and byte length matched `manifest.json` (eliminating manifest/export mismatch and TOCTOU).
   - Rejects duplicate `campaign_export` roles, duplicate artifact paths, directory-vs-manifest/export `campaign_id` mismatches, altered `campaign_spec_sha256` / config fingerprints, missing artifacts, and invalid/revoked signatures.
   - `GET /campaigns/{id}` fails closed with `ErrorCategory.EVIDENCE_INTEGRITY` (HTTP 500) whenever structural verification fails; invalid/revoked signatures render a prominent `role="alert"` failure banner and never a valid badge.
3. **Campaign API authorization (`config.py`, `api/auth.py`, `api/routes/campaigns.py`):**
   - Fail-closed by default: unauthenticated callers (`public_demo`) see ONLY explicitly approved public demo campaigns in `public_campaigns_dir` (`<recorded_dir>/campaigns`).
   - Private campaigns in `<artifacts_dir>/campaigns` require either `MOODY_OPERATOR_TOKEN` (`operator`) or least-privilege `MOODY_CAMPAIGN_READER_TOKEN` (`campaign_reader`, optionally constrained by `MOODY_CAMPAIGN_READER_SCOPES`).
   - Read-only `campaign_reader` credentials cannot invoke `/operator/*` routes (returns HTTP 401) and cannot mutate state.
   - Browser clients never receive credentials; Next.js passes `mb_operator` (`HttpOnly; SameSite=Strict`) server-to-server only.
4. **Canonical serialization (`evidence/canonical.py`, `signing.py`):**
   - `mb-jcs-v2` (new signing default): RFC 8785 §3.2.2.3 ECMAScript number formatting (`-0.0` → `0`, `1.0` → `1`, matching Node.js `JSON.stringify` byte-for-byte), RFC 8785 §3.2.3 UTF-16 code-unit key sorting, JS-safe integer range enforcement `[-(2^53-1), +(2^53-1)]`, plus documented extension: Unicode NFC normalization with strict rejection of NFC key collisions, duplicate JSON keys, and lone surrogates.
   - Verified cross-language in CI against real Node.js `v20.20.0` (`test_cross_language_python_and_node_canonical_vectors`).
   - Historical `mb-jcs-v1` manifests remain verifiable (`canonical_format="mb-jcs-v1"`); `mb-jcs-v1` is explicitly documented as NOT RFC 8785-compliant due to Python float formatting (`0.0`/`1.0`) and code-point sorting.

## 3. Additional Audited Surfaces

- **Arbitrary command execution prevention:** `scenario-reproduce` and `campaign-verify` never execute commands stored inside imported evidence; reproduction requires explicit operator-supplied flags bound via SHA-256 fingerprints (`TD-24`, closed).
- **Campaign resource enforcement:** `CampaignBudgetLedger` enforces atomic pre-reservation (`enforced_hard` on worlds/external agents; `post_call_accounted` on host MCP; `advisory_estimate` on inference cost — never presented as a provider billing cap).
- **Transactional persistence & crash recovery:** Qualified across 10 real OS `SIGKILL` process-crash boundaries + concurrent OS `fcntl.flock` lock race + corrupt artifact quarantine (`tests/unit/test_sprint30_process_crash_and_boundaries.py`). Hardware power-loss durability is **not** claimed.
- **Dependency & supply-chain security:**
  - Runtime dependencies declared explicitly in `pyproject.toml` and locked in `uv.lock`; AST regression test (`test_backend_uses_only_declared_runtime_http_client`) ensures no undeclared dev-only imports (`httpx` -> `httpx2` fixed in Sprint 30).
  - Secret scanning (`gitleaks` full-history CI check) passes.
  - **Advisory note:** Next.js `16.4.4` emitted an upstream npm security advisory warning during `pnpm --dir frontend build`; upgrading Next.js is recommended before public hosted deployment (tracked for release hygiene).
- **Open Credential Blocker (`TD-01`):** Historical Vultr credential rotation (`VULTR_API_KEY` and `MOODY_VULTR_API_KEY` from 2026-11-05 iCloud exposure) remains `OWNER_CONFIRMATION_REQUIRED` ([key-rotation.md](key-rotation.md)). No secret values are reproduced in this dossier.

## 4. Review Status

- **Internal adversarial regression campaign:** `PASS` (Sprint 29 + Sprint 30 suites + Playwright auth/integrity checks + hosted CI secret scan & Docker containment).
- **Independent third-party security review:** `NOT_RUN` (required prior to public release / hosted production deployment).
