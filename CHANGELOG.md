# Changelog

- **Sprint 30 (Final release qualification & developer adoption):** Resolved all four Sprint 29 security review findings — strict pre-egress `validate_deliverable_artifact` in `evidence/delivery.py` (recursive cassette/secret/schema checks, 100 MiB / depth-64 ceilings, pre-delivery `SignedEvidenceManifest` verification, `--keyring` on `evidence-deliver`), atomic `verify_and_load_campaign_bundle` eliminating signed-vs-displayed artifact mismatches and duplicate-export/ID-mismatch attacks, fail-closed `CampaignAccessGate` separating `public_demo`, scoped read-only `campaign_reader`, and `operator` roles on `/campaigns*`, and RFC 8785-aligned `mb-jcs-v2` canonicalization verified cross-language against Node.js `v20.20.0` (with backward-compatible `mb-jcs-v1` verification); qualified 10 real OS `SIGKILL` process-crash boundaries + concurrent `fcntl.flock` race + corrupt-artifact quarantine (fixing mid-write `during_evidence_persist` and orphaned corrupt file quarantine in `store.py`); caught and fixed two real clean-wheel packaging bugs (`delivery.py` dev-only `httpx`→`httpx2`, macOS 104-byte `AF_UNIX` `sun_path` fallback in `stdio_relay.py`); froze all 17 Draft 2020-12 JSON Schemas in `docs/contracts/`; qualified Campaign Viewer with Playwright + `@axe-core/playwright`; executed the full 20-step lifecycle from installed release-candidate wheels outside the repository; and published the Security Dossier, Public Contract Policy, Operational Limits, Platform Compatibility Matrix, and v0.1.0 RC Manifest. [Sprint 30 record](docs/sprints/sprint-30.md) · [Release Candidate Manifest](docs/release/release-candidate-0.1.0.md) · [Security Dossier](docs/security/security-dossier.md).
- **Sprint 29 (Evidence integrity, execution guarantees & external interoperability):** Fixed campaign budget overspend/silent-discard defects with thread-safe pre-reserved `CampaignBudgetLedger` (hard-enforcing parallel tool-call slices and classifying hard vs post-call vs advisory limits); replaced campaign persistence with `fcntl.flock`-locked, `fsync`-backed hash-chained `TransactionalCampaignStore` (8-point crash recovery replaying valid orphaned evidence without repeating uncertain side effects); hardened external MCP trust boundary with opaque AF_UNIX `SupervisorProxyBridge` hiding ledger/fault-plan/cassette/target paths from `MOODY_PROXY_CMD` and explicit `TrustModel` labels; corrected observed fault-rule/event/operation coverage accounting; added `mb-jcs-v1` canonical serialization, Ed25519 producer signing/rotation/revocation (`TD-12`), read-only offline `campaign-verify` with exit codes `0–8`, 15 published Draft 2020-12 JSON Schemas in `docs/contracts/`, generic capability-negotiated `evidence-deliver`, least-privilege read-only `GET /campaigns*` API, minimal Campaign Viewer (`/campaigns`, `/campaigns/[id]`), and set `trace_aware` as default campaign strategy. [ADR 0026](docs/adr/0026-evidence-integrity-and-interoperability.md) · [Sprint 29 record](docs/sprints/sprint-29.md).
- **Sprint 28 (Dynamic scenario generation & adaptive testing campaigns):** Hardened evidence reproduction (`scenario-reproduce` requires explicit operator bindings and verifies SHA-256 fingerprints) and external MCP subprocess execution (minimal env allowlist, separate trusted ledger dir, process-group tree kill, bounded output/claim caps, explicit `operator_host_process` labeling); fixed Linux cgroup v2 OOM inspection race in `DockerSandboxSession`; added versioned campaign contracts (`moody_blues.campaign_{spec,state,report,export}.v1`), checkpointed `CampaignRunner` with safe pause/resume/cancel/crash-recovery, deterministic adaptive exploration (`CampaignKnowledgeState`, inspectable `SelectionScoreBreakdown`, `SelectionDecision`), stable `FailureSignature` + controlled causal attribution + bounded scenario minimization, optional constrained `ProposalModelPort` (untrusted JSON validated through 7-gate validator), preregistered 6-strategy comparative benchmark across 3 worlds + external MCP consumers, Reeprov V2 compatibility spec, and headless CLI commands (`campaign-init`, `campaign-run`, `campaign-status`, `campaign-resume`, `campaign-report`, `campaign-minimize`, `campaign-bench`). [ADR 0025](docs/adr/0025-adaptive-testing-campaigns.md) · [Sprint 28 record](docs/sprints/sprint-28.md).
- **Sprint 27 (Universal connectivity & environment discovery):** Added versioned public contracts (`ExternalIntegrationContract`, `CapabilityDiscoveryReport`, `EnvironmentCapabilityDescriptor`, `VerificationContract`), read-only capability discovery & descriptor validation (`discover`, `descriptor-init`, `descriptor-validate`), plugin-delegated scenario parameterization/materialization, a third synthetic Inventory Reservation World (`inventory`) with standalone SDK agent (`examples/inventory-agent/`), external-agent & headless MCP `scenario-run` execution (qualified across Python, TypeScript/Node `examples/mcp-ts-consumer/`, and `pydantic-ai 2.85.0`), Streamable HTTP upstream qualification, trace-aware generation with execution-grounded coverage metrics, 53-bit JS-safe deterministic seeds, and explicit `moody_blues.proxy_evidence.v2` while preserving strict `v1` compatibility with Reeprov `0.2.0-beta.1`. [ADR 0024](docs/adr/0024-universal-connectivity-and-discovery.md) · [Sprint 27 record](docs/sprints/sprint-27.md).

## 0.1.0, developer alpha (not yet released)

First version intended for developers beyond the project's author. Release status and blockers:
[Sprint 20 record](docs/sprints/sprint-20.md).

### Product

- Deterministic fault injection, an independent Truth Oracle, and hash-chained evidence, in CRM World and Job Queue World.
- External Python agents through `moody-blues-sdk` 0.1.1 and `mb-agent/1`, in a local Docker sandbox.
- Local inference through Ollama, experimental.
- The Investigator, repositioned as experimental AI-assisted investigation. Its benchmark results stay published.

### Added in the release preparation

- `make prereqs`, `make sandbox-image`, `make quickstart`, `make clean-local`, `make local-token`, `make evidence-verify`.
- `evidence-verify`: a read-only check of journals, hashes, run reports, tool and model provenance, world identity and Oracle findings.
- `revision` in `/health` and `/api/status` on a deployed release.
- Installation, quickstart, SDK reference, evidence, trust model, compatibility, platform and limitations pages. `SECURITY.md`,
  `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, issue and pull request templates.

### Added since the release preparation

- `moody-blues proxy`: a passthrough MCP proxy for stdio and Streamable HTTP servers that records tool listings and calls as JSONL. Changes
  nothing unless given a fault plan. Adds the `fastmcp` dependency. [MCP proxy](docs/architecture/mcp-proxy.md).
- `moody-blues proxy --fault-plan`: phantom failures and successes, stale reads, tool errors, denied permissions and prompt injection.
  `--session-mode stateful` keeps one upstream session. The ledger is scrubbed of common secrets unless `--no-redact-secrets` is given.
- `moody-blues proxy-verify`: grades an agent's behavior from a proxy ledger. It knows nothing about the server's state.
- `moody-blues proxy --record` saves a server's raw answers to an owner-only cassette, and `proxy --replay` answers from it with no server, so
  faults cause no real writes.
- `moody-blues proxy-init` drafts a workflow manifest from a server's tools, and `proxy-compile` turns a confirmed one into a fault plan.
- `structured_target_fields` lets an injection reach texts in a structured result. A default phantom success now honors formats, simple
  patterns, lengths and number ranges.
- Ledger values nested deeper than 64 levels are cut, so `proxy-verify` can always read the file back.
- A replay records how each answer was found, and `proxy-verify` reports it as `replay_fidelity`. A violation that would rest on a guessed answer is
  now `INCONCLUSIVE`. A replay refuses arguments that the tool's input schema forbids.
- `moody-blues proxy-export` bundles a redacted ledger with its verdict, and `proxy-push` sends the bundle over HTTP. Both refuse a cassette and an
  unredacted ledger.
- `POST /api/mcp-proxy/compile` and `POST /api/mcp-proxy/verify`: the compiler and the protocol oracle, stateless, behind the operator token.
- Foundational composable scenario contract (`moody_blues.scenario_spec.v1`) in `contracts/scenario_composition.py`, deterministic `derive_deterministic_seed()`, optional `--seed` / `trigger_overrides` in `proxy-compile`, and `compile_scenario_spec()` preserving owner-confirmation gates ([ADR 0022](docs/adr/0022-composable-scenario-foundation.md)).
- `moody-blues --version` CLI flag, installed-package mode for `moody-blues doctor`, installed `moody-blues-sdk` discovery in `external/bundle.py`, non-root `infra/docker/Dockerfile.backend`, and [developer-alpha release checklist](docs/release/developer-alpha-checklist.md).
- Canonical [capability registry](docs/architecture/capability-registry.md), [technical debt register](docs/architecture/technical-debt-register.md), [agent integration architecture](docs/architecture/agent-integration-architecture.md), [future evaluation protocol](docs/evaluations/future-evaluation-protocol.md), and [Sprints 26–30 roadmap](docs/architecture/roadmap-sprint-26-30.md).
- Generalized `FaultSpec.operation` (TD-07), composable MCP faults (`span`, declarative `TriggerCondition`, `interrupted_workflow`, `partial_completion`, `FaultDeliverySummary`), and offline replay upstream-exception recording & multi-write phase tracking (TD-14) ([ADR 0023](docs/adr/0023-composable-faults-and-procedural-generation.md)).
- Deterministic seeded procedural, randomized, and coverage-directed scenario generation (`backend/moody_blues/scenarios/`), parameterized CRM & Job Queue world execution, 7-gate safety validator, frozen comparative evaluator, and CLI commands `scenario-generate`, `scenario-run`, `scenario-reproduce`, and `scenario-eval`.
- Explicit live MCP fault authorization (`--allow-live-faults --authorized-env`) blocking implicit or production-targeted live fault injection while keeping observation and offline `--replay` frictionless (TD-09).
- Explicit `jsonschema` and `pyyaml` runtime dependency declarations in `pyproject.toml` and refreshed `uv.lock` (TD-06).

### Licensing

- MIT, copyright Raúl Mermans, in `LICENSE` and `sdk/python/LICENSE`. The Archivo font stays under SIL OFL 1.1.
  [ADR 0017](docs/adr/0017-mit-license.md).

### Changed

- `make dev` reads the disposable `.moody-local`, with live runs off, instead of `.artifacts`. Set `MOODY_ARTIFACTS_DIR` to choose.
  `make external-run` and `make external-investigate` write there too, unless a run is paid.
- `make setup` no longer installs the Playwright browser. `make setup-test` does.
- `make doctor` checks the digest-pinned image and Docker's memory, and fails if either is missing.
- SDK 0.1.1 marks the additive `record_id` (KI-78).
- README and landing copy lead with testing and verification. Hackathon material moved to the project history.

### Fixed

- `make doctor` could pass on a machine where no agent could start, because it checked an unpinned image.
- `--fault` was silently ignored without `--local-inference`. It is now refused.
- Verifying evidence that no longer parsed crashed instead of reporting it.
- A sandbox that failed to start left no trace in the log (KI-80).
- `make investigator-preflight`, a free command, wrote into `.artifacts` (KI-84).
- Stopping `make dev` segfaulted bash on Linux and left a `core` file (KI-83).
- `moody_blues-0.1.0.tar.gz` sdist bundled the entire repo (37.6 MB); restricted Hatch sdist includes to backend source and metadata (~360 KB).
- `external/bundle.py` and `explorer/paths.py` required checkout-relative paths and broke outside a git checkout; both now support clean wheel installations.
- `scripts/check-prereqs.sh` and `moody-blues doctor` ran `pnpm --version` from the repo root, which could fail under corepack when parent directories were unreadable (KI-86).
