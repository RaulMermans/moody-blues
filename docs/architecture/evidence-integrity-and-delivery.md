# Evidence Integrity, Cryptographic Attribution & External Interoperability

This document covers the Sprint 29 evidence integrity, offline verification, public JSON Schema, and capability-negotiated delivery contracts (`backend/moody_blues/evidence/`, `docs/contracts/`, and `backend/moody_blues/api/routes/campaigns.py`).

## 1. Canonical Serialization (`mb-jcs-v1`)

All hashed and signed manifests serialize via `backend/moody_blues/evidence/canonical.py`:
- UTF-8 bytes without BOM (`ensure_ascii=False`) after Unicode NFC normalization of all strings and keys.
- Lexicographically sorted object keys, compact separators `(",", ":")`.
- Strict rejection of `NaN`, `Infinity`, `-Infinity`, and integers outside IEEE-754 JavaScript-safe range `[-(2^53 - 1), +(2^53 - 1)]`.
- Negative zero (`-0.0`) normalized to `0.0`.

## 2. Cryptographic Producer Attribution (Ed25519, TD-12)

Moody Blues uses Ed25519 (RFC 8032 via `cryptography`) to bind a `SignedEvidenceManifest` (`moody_blues.signed_manifest.v1`) to its producer key and artifact SHA-256 hashes:

```bash
# 1. Generate producer keypair (private key written mode 0600; never exported)
uv run moody-blues evidence-keygen \
  --out-dir /path/to/keys --producer-id ci-runner-01 --keyring-out /path/to/trusted-keyring.json

# 2. Sign a campaign export bundle
uv run moody-blues campaign-sign \
  --export /path/to/campaign/campaign-export.json \
  --private-key /path/to/keys/mbk_<id>.private.pem \
  --producer-id ci-runner-01 \
  --out /path/to/campaign/manifest.json

# 3. Verify offline (read-only; executes zero commands)
uv run moody-blues campaign-verify \
  --target /path/to/campaign/manifest.json \
  --keyring /path/to/trusted-keyring.json \
  --require-signature --json
```

### Explicit Authority Boundaries

| Distinction | What It Establishes | What It Does **NOT** Establish |
|---|---|---|
| **Content integrity** | SHA-256 hashes match the exact files on disk | Does not prove who created the files |
| **Cryptographic producer attribution** | Holder of `key_id` private key signed the canonical manifest | **Does not prove producer claims or verdicts are true** |
| **Trusted execution provenance** | Records `trusted_world_engine`, `isolated_sandbox`, or `trusted_operator_host` | `trusted_operator_host` is **not** hostile-code containment |
| **Authoritative committed state** | `TruthOracle` read-only verification in synthetic SQLite worlds | Does not apply to external MCP servers |
| **External assertions** | `ProtocolOracle` ledger grading & owner-confirmed manifests | Never proof of external business completion |
| **Independent evaluation** | Offline `campaign-verify` checks structure, hashes, accounting & signatures | Does not re-run the target agent |

## 3. Offline Verification Exit Codes (`campaign-verify`)

| Exit Code | Status | Meaning |
|---:|---|---|
| `0` | `valid_and_signed` | All schemas, artifact hashes, accounting invariants, and trusted Ed25519 signature passed |
| `0` | `valid_unsigned` | Valid unsigned evidence (accepted when `--require-signature` is omitted) |
| `3` | `valid_unsigned` | Valid unsigned evidence refused because `--require-signature` was requested |
| `4` | `unknown_signer` / `revoked_signer` | Signature verified/parsed but signer `key_id` is absent from keyring or explicitly revoked |
| `5` | `invalid_signature` | Payload hash mismatch or invalid Ed25519 signature |
| `6` | `missing_artifact` / `damaged_evidence` | Missing file, corrupt JSON, hash/size mismatch, or unsafe path traversal |
| `7` | `unsupported_version` | Unknown or unsupported `schema_version` |
| `8` | `inconsistent_accounting` | Internal count, verdict, rule, fingerprint, or budget accounting contradiction |

## 4. Published Machine-Readable JSON Schemas (`docs/contracts/`)

All 15 public contracts are published as Draft 2020-12 JSON Schemas in `docs/contracts/` and regression-tested against both Pydantic models and standalone `jsonschema` validation:
- `external-integration.v1.schema.json`, `capability-discovery.v1.schema.json`, `environment-descriptor.v1.schema.json`
- `scenario-spec.v1.schema.json`, `generated-run-evidence.v1.schema.json`, `generated-mcp-run-evidence.v1.schema.json`
- `proxy-evidence.v1.schema.json`, `proxy-evidence.v2.schema.json`
- `campaign-spec.v1.schema.json`, `campaign-report.v1.schema.json`, `campaign-export.v1.schema.json`
- `signed-manifest.v1.schema.json`, `trusted-keyring.v1.schema.json`, `verification-result.v1.schema.json`, `receiver-capabilities.v1.schema.json`

Regenerate deterministically with `uv run moody-blues contracts-export --out-dir docs/contracts`.

## 5. Capability-Negotiated Delivery (`evidence-deliver`)

External receivers advertise `moody_blues.receiver_capabilities.v1` (`supported_schemas`, `max_payload_bytes`, `auth_scheme`, `supported_signing_algorithms`, `require_signed_manifest`, `supports_idempotency_key`, `duplicate_status_code`). `moody-blues evidence-deliver`:
- Refuses any destination origin not listed in `--authorized-origin`.
- Refuses any artifact lacking `contains_unredacted_payloads: false`.
- Refuses unsupported schemas with `status="incompatible"` instead of silently downgrading semantics.
- Sends once with `follow_redirects=False` and `Idempotency-Key` / `X-Moody-Delivery-Id`, never prints credentials, detects duplicates, and classifies transport failures as `uncertain` without blind retries.

## 6. External MCP Trust Models

- **`trusted_operator_host`:** Explicitly authorized operator host executable with minimal `SAFE_BASE_ENV_KEYS` environment, opaque AF_UNIX `SupervisorProxyBridge` (hiding `--ledger`, `--fault-plan`, `--replay`, and `--target` from `MOODY_PROXY_CMD`), process-group termination, and output caps. Provides accidental-leak hardening, **not** hostile-code containment against a same-UID host process.
- **`isolated_sandbox`:** Pinned Docker container sandbox (`DockerSandboxRunner` for `mb-agent/1` targets) with network disabled, read-only root, memory/PID/CPU limits, and zero host evidence access.

## 7. Read-Only Campaign Evidence API & Viewer

- Backend endpoints (strictly read-only over `<artifacts_dir>/campaigns/<cmp_id>`): `GET /campaigns`, `GET /campaigns/{campaign_id}`, `GET /campaigns/{campaign_id}/verify`.
- Frontend Campaign Viewer: `/campaigns` and `/campaigns/[id]` (server-rendered via `frontend/src/lib/evidence.ts`; zero browser-to-backend calls; zero aggregate reliability scores).
