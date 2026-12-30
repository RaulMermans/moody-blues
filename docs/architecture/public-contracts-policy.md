# Public Contract Freeze & Versioning Policy (v0.1.0 Release Candidate)

_Frozen in Sprint 30 (2026-12-30). Machine-readable Draft 2020-12 JSON Schemas live in
`docs/contracts/` and are regression-tested against Pydantic models on every CI run._

## 1. Frozen Public Contracts (17 Schemas)

| Schema File | Contract ID | Maturity Tier | Notes |
|---|---|---|---|
| `external-integration.v1.schema.json` | `moody_blues.external_integration.v1` | Developer-Alpha (Frozen RC) | Generic external agent integration contract |
| `capability-discovery.v1.schema.json` | `moody_blues.capability_discovery.v1` | Developer-Alpha (Frozen RC) | Read-only capability discovery report |
| `environment-descriptor.v1.schema.json` | `moody_blues.environment_descriptor.v1` | Developer-Alpha (Frozen RC) | Reusable environment descriptor for procedural generation |
| `scenario-spec.v1.schema.json` | `moody_blues.scenario_spec.v1` | Developer-Alpha (Frozen RC) | Composable declarative scenario specification |
| `generated-run-evidence.v1.schema.json` | `moody_blues.generated_run_evidence.v1` | Developer-Alpha (Frozen RC) | World / external-agent generated run evidence |
| `generated-mcp-run-evidence.v1.schema.json` | `moody_blues.generated_mcp_run_evidence.v1` | Developer-Alpha (Frozen RC) | Headless MCP generated run evidence |
| `proxy-evidence.v1.schema.json` | `moody_blues.proxy_evidence.v1` | **Stable (Interop Qualified)** | Strict V1 proxy evidence (Reeprov `0.2.0-beta.1` compatible) |
| `proxy-evidence.v2.schema.json` | `moody_blues.proxy_evidence.v2` | Developer-Alpha (Frozen RC) | Extended proxy evidence (V2 faults, replay errors, scenario metadata) |
| `campaign-spec.v1.schema.json` | `moody_blues.campaign_spec.v1` | Developer-Alpha (Frozen RC) | Adaptive campaign specification |
| `campaign-report.v1.schema.json` | `moody_blues.campaign_report.v1` | Developer-Alpha (Frozen RC) | Campaign coverage, verdicts, signatures & budget report |
| `campaign-export.v1.schema.json` | `moody_blues.campaign_export.v1` | Developer-Alpha (Frozen RC) | Portable redacted campaign evidence export |
| `signed-manifest.v1.schema.json` | `moody_blues.signed_manifest.v1` | Developer-Alpha (Frozen RC) | Ed25519 signed manifest (`mb-jcs-v2` default; `mb-jcs-v1` verified) |
| `trusted-keyring.v1.schema.json` | `moody_blues.trusted_keyring.v1` | Developer-Alpha (Frozen RC) | Producer public keys with rotation & revocation |
| `verification-result.v1.schema.json` | `moody_blues.verification_result.v1` | Developer-Alpha (Frozen RC) | Offline `campaign-verify` result & exit codes `0–8` |
| `receiver-capabilities.v1.schema.json` | `moody_blues.receiver_capabilities.v1` | Developer-Alpha (Frozen RC) | External receiver capability advertisement |
| `campaign-list.v1.schema.json` | `moody_blues.campaign_list.v1` | Developer-Alpha (Frozen RC) | Read-only `GET /campaigns` response |
| `campaign-detail.v1.schema.json` | `moody_blues.campaign_detail.v1` | Developer-Alpha (Frozen RC) | Read-only `GET /campaigns/{id}` verified detail response |

Additional frozen interfaces:
- **External Agent Protocol:** `mb-agent/1` (`moody-blues-sdk` `0.1.1`, stdlib-only Python 3.12+) — **Developer-Alpha (Frozen RC)**.
- **CLI surface:** `moody-blues` (`0.1.0`) — **Developer-Alpha (Frozen RC)**.
- **Autonomous Model-Assisted Investigator:** **Experimental** (remains experimental until controlled live evaluation demonstrates an advantage over deterministic `trace_aware` generation).
- **Unsupported:** Arbitrary uploaded Python world plugins, arbitrary executable scenario definitions, uncontained `mb-agent/1` execution, native Windows POSIX locking/AF_UNIX, silent V2→V1 evidence downgrades, and production fault injection.

## 2. Compatibility, Deprecation & Migration Rules

1. **No silent breaking changes:** Removing fields, tightening accepted enums, or altering verification semantics requires a new `schema_version` (e.g. `.v2`) while retaining read/verify compatibility for the prior major schema version.
2. **Additive changes:** Optional fields with safe defaults may be added within a minor release without breaking strict consumers only when consumers opt into the new version; closed strict contracts (`proxy_evidence.v1`) never gain new fields.
3. **Canonicalization compatibility:** `mb-jcs-v2` is the default signing format from Sprint 30 onward. Offline verifiers MUST continue verifying historical `mb-jcs-v1` manifests by dispatching on `signature.canonical_format`.
4. **Deprecation notice:** Any deprecated CLI flag or contract version will be documented in `CHANGELOG.md` for at least one full minor release cycle before removal.
5. **Automated drift prevention:** `test_published_json_schemas_match_models_and_validate_independently` fails CI if any Pydantic contract diverges from `docs/contracts/*.schema.json` (`moody-blues contracts-export`).
