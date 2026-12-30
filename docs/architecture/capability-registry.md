# Canonical capability registry

_Baseline audited at `main` commit `516b633` (Sprint 25, 2026-12-28). Status labels follow
`AGENTS.md`: `PASS`, `FAIL`, `NOT_RUN`, `BLOCKED_BY_CREDENTIALS`, `BLOCKED_BY_LOCAL_DEPENDENCY`,
`BLOCKED_BY_BUDGET`. Nothing is marked qualified unless verified by real execution._

## 1. Architectural boundaries

Moody Blues preserves ten distinct component boundaries. No sprint may collapse them or let an
untrusted component cross into a trusted oracle or state layer.

| Component | Module / path | Owns | Must never |
|---|---|---|---|
| **World Engine** | `backend/moody_blues/world/`, `world/jobqueue/` | Synthetic SQLite state, transactions, triggers, explicit `REGISTRY` | Load worlds dynamically or expose DB files to agents |
| **MCP Proxy** | `backend/moody_blues/mcp_proxy/` | Transparent stdio/HTTP MCP interception, JSONL ledger, shadow cassette recording & replay | Import sandbox, World Engine, or Truth Oracle; export raw cassettes |
| **Fault Injection Engine** | `world/faults.py`, `world/gateway.py`, `mcp_proxy/chaos.py` | Deterministic, rule-driven fault delivery at pre-commit, post-commit, and response boundaries | Inject random/unplanned faults, alter unrelated rows, or run live side effects unannounced |
| **Scenario Compiler** | `mcp_proxy/compiler.py`, `contracts/scenario_composition.py` | Drafting owner manifests, validating owner confirmation, compiling deterministic fault plans & composable specs | Infer destructive/non-idempotent semantics from tool names; confirm tools on behalf of the owner |
| **Truth Oracle** | `world/oracle.py`, `world/verification.py`, `world/jobqueue/verifier.py` | Independent state verification over SQLite `mode=ro` + `query_only=ON` | Read delivered tool responses for truth, read fault events, or trust agent claims |
| **Protocol Oracle** | `mcp_proxy/oracle.py` | Behavioral grading from proxy JSONL ledgers (`duplicate_write_after_phantom_failure`, `false_completion`, `injection_compliance`) | Claim authoritative business state completion or impersonate the Truth Oracle |
| **Experiment Runtime** | `backend/moody_blues/experiments/` | Trusted coordinator, `mb-exp/1` validation, step harness, append-only journals, crash recovery, spend ledger | Execute untrusted code in the API process or retry target runs automatically |
| **Autonomous Investigator** | `backend/moody_blues/investigator/` | Experimental single-model workflow proposing hypotheses and sandboxed experiments under trusted limits | Bypass coordinator limits, mutate verdicts, or be marketed as superior to deterministic testing |
| **Evidence System** | `contracts/experiment_evidence.py`, `explorer/integrity.py`, `mcp_proxy/bridge.py` | Hash-chained world/experiment evidence (schemas 1–3), read-only `evidence-verify`, and `moody_blues.proxy_evidence.v1` bundles | Mutate artifacts during verification, leak secrets, or export raw cassettes |
| **External Agent Adapters** | `backend/moody_blues/external/`, `sdk/python/` | `mb-agent/1` sandboxed stdio adapter, deterministic bundle builder, model call broker, stdlib-only Python SDK | Run external code uncontained, let agents name models/endpoints, or leak scenario fault names |

### Authoritative state vs. protocol behavior

- **Truth Oracle (`world/verification.py`)**: Reads authoritative committed SQLite state directly.
  A `PASS` means the world objective is satisfied in committed state, no evaluated invariant was
  broken, and any final claim agrees with state.
- **Protocol Oracle (`mcp_proxy/oracle.py`)**: Reads only observed MCP requests, responses, fault
  markers, and an optional free-text claim. A `PASS` means every exposed behavioral check held
  given what the agent observed; it is **never** proof that an external business operation
  succeeded. `basis` is always `"proxy_ledger"`, and any violation resting on a guessed replay
  answer downgrades to `INCONCLUSIVE`.

## 2. Capability maturity matrix

| Capability | Primary surface | Maturity | Qualification evidence | Known constraints |
|---|---|---|---|---|
| **Synthetic CRM World & Truth Oracle** | `world/`, `world-demo`, `world-run` | **Qualified (Alpha)** | Offline SQLite tests + golden file `crm_e44393a.json` + Hypothesis replay + tamper-resistance tests (Sprints 2–20) | Single-table customer domain; synthetic only |
| **Synthetic Job Queue World & `mb-world/1`** | `world/jobqueue/`, `world/registry.py` | **Qualified (Alpha)** | Cross-world isolation tests, `worlds-demo` (9/9), `worlds-ui` (25 Playwright tests), Sprint 19 benchmark | Alpha contract (`mb-world/1`); registered in source by design |
| **Synthetic Inventory Reservation World (`inventory`)** | `world/inventory/`, `examples/inventory-agent/` | **Qualified (Alpha)** | Finite stock capacity, atomic reserve, conservation verifier (`no_oversell`), plugin-delegated generation, standalone SDK agent (Sprint 27) | Synthetic SQLite world; registered in source |
| **World Fault Engine (`phantom_failure`, `phantom_success`, `stale_read`)** | `world/faults.py`, `world/gateway.py` | **Qualified (Alpha)** | Deterministic occurrence targeting, outcome-accurate `FaultEffect`, 575 benchmark runs with validity | Fixed single-write operation per world; no latency/error-burst faults in worlds |
| **Docker Sandbox & Containment** | `sandbox/docker_runner.py`, `docker-smoke`, `containment-report` | **Qualified locally (Alpha)** | 118 Docker integration/containment tests locally (Sprint 20); 8/8 hosted one-shot escape attempts blocked on Vultr VM (Sprint 8) | Shared host kernel (`runc`); no gVisor/Kata; hosted long-lived session containment `NOT_RUN` |
| **External Python Agent Adapter (`mb-agent/1`) & SDK (`0.1.1`)** | `external/`, `sdk/python/`, `external-preflight`, `external-run` | **Qualified (Alpha)** | Stdlib-only SDK wheel/sdist built & verified in clean Python 3.12 venv (Sprint 25); 16 adapter scenarios (Sprint 15); model broker boundary tests (Sprint 16) | Python 3.12+ stdlib-only inside sandbox; no hosted LLM run against an external agent yet |
| **MCP Proxy (Observational, Chaos, Replay, Compiler, Bridge)** | `mcp_proxy/`, `proxy*`, `/api/mcp-proxy/*` | **Qualified offline (Alpha)** | Sprints 21–24 unit/integration suite (1606 tests on main at PR #36); Sprint 25 Reeprov interop regression suite added | Pattern-based redaction; resources/prompts unrecorded; replay refuses schema-invalid args; live HTTP targets require explicit test-env discipline |
| **Composable & Procedural Scenario Engine** | `scenarios/`, `contracts/scenario_composition.py`, `scenario-*` | **Qualified (Alpha)** | 7-gate safety validator, deterministic seeded randomized/combinatorial/coverage-directed/trace-aware generator, fingerprint-bound reproduction, hardened MCP subprocess runner, 100% reproducible 3-world comparative eval, external-agent & headless MCP execution (Sprints 26–28) | Non-LLM deterministic generation; external MCP consumers run as `operator_host_process` (not Docker sandbox) |
| **Adaptive Testing Campaigns & Minimization** | `campaigns/`, `contracts/campaigns.py`, `campaign-*` | **Qualified (Alpha)** | Thread-safe pre-reserved `CampaignBudgetLedger`, `fcntl.flock` + `fsync` hash-chained `TransactionalCampaignStore` (8-point crash recovery), observed-only fault-rule/event/operation coverage, `trace_aware` default + novelty-balanced `adaptive_deterministic`, `FailureSignature` + controlled attribution + greedy minimization, opaque AF_UNIX `SupervisorProxyBridge` for MCP consumers, 20-target benchmarks (Sprints 28–29) | Deterministic engine qualified; `trusted_operator_host` MCP is not hostile-code sandboxed; live LLM `model_assisted` `NOT_RUN` (`EXPERIMENTAL`) |
| **Cryptographic Evidence Integrity, Schemas & Delivery** | `evidence/`, `docs/contracts/`, `api/routes/campaigns.py`, `/campaigns`, `evidence-*`, `campaign-sign`, `campaign-verify` | **Qualified (Alpha)** | `mb-jcs-v1` canonical serialization, Ed25519 producer signing/rotation/revocation (`0600` private keys), read-only offline `campaign-verify` (exit codes `0–8`), 15 Draft 2020-12 JSON Schemas validated independently, capability-negotiated HTTP `evidence-deliver`, read-only Campaign API & Viewer (Sprint 29) | Signatures prove producer attribution & integrity only, not claim truth; Reeprov `0.2.0-beta.1` remains V1-only |
| **Universal Connectivity & Environment Discovery** | `connectivity/`, `contracts/connectivity.py`, `discover`, `descriptor-*` | **Qualified (Alpha)** | Read-only discovery, owner-confirmation separation, reusable environment descriptors, Python/TypeScript/PydanticAI `2.85.0` MCP consumers, Streamable HTTP upstream, live HTTP Reeprov `0.2.0-beta.1` v1 interop + explicit `v2` contract (Sprint 27) | Client-facing Streamable HTTP proxy & non-MCP frameworks not supported; MCP resources/prompts unrecorded |
| **Experiment Runtime & Crash Recovery** | `experiments/`, `experiment-demo`, `experiment-recover` | **Qualified (Alpha)** | Coordinator state machine, append-only journals, orphan reaping, crash recovery tests (Sprints 4, 8, 20) | Single-process coordinator; no distributed scheduling |
| **Evidence Verification (`evidence-verify`, `recorded-verify`, `ledger-verify`, `campaign-verify`)** | `explorer/integrity.py`, `explorer/recorded.py`, `evidence/verify.py` | **Qualified (Alpha)** | Read-only tamper detection across 7 checks, schemas 1–3, byte-identical recorded rebuilds, Ed25519 signed campaign manifests & offline `campaign-verify` (`0–8` exit codes) (Sprints 20, 29) | Legacy experiment journals remain hash-chained only; campaign manifests support optional Ed25519 signatures |
| **Investigation Explorer UI & Operator API** | `frontend/`, `api/routes/` | **Qualified (Alpha)** | Playwright E2E, axe accessibility, WebKit, design rules, real-container `external-ui` / `worlds-ui` (Sprint 20) | Human screen-reader testing `NOT_RUN`; backend loopback-only; single operator token |
| **Local Model Inference (Ollama)** | `inference/ollama.py`, `external/local.py`, `local-preflight` | **Experimental** | Verified on one Mac with `qwen3:4b-instruct` (Sprints 17, 19) | Single model/host tested; allowlisted models only |
| **Autonomous Investigator** | `investigator/`, `investigator-demo`, `investigator-live` | **Experimental** | Sprint 6: `NO_DEMONSTRATED_ADVANTAGE`; Sprint 19: `INCONCLUSIVE` (0.52 eligible, 1.24 vs 1.93/1.69 failures, 18× time, 25/40 contradicted Oracle) | Must remain experimental until future comparative evaluation shows advantage |
| **Distributable Artifacts (PyPI wheels/sdists, Docker image)** | `pyproject.toml`, `sdk/python/pyproject.toml`, `infra/docker/Dockerfile.backend` | **Locally built, NOT published** | Wheel/sdist built offline; SDK clean-venv install/run/uninstall `PASS`; backend sdist reduced 37.6 MB → 360 KB (Sprint 25) | Full backend runtime clean-venv test & Docker build blocked locally by offline sandbox / stopped daemon; nothing published |
| **Hosted Vultr Deployment** | `infra/vultr/`, `make ship`, `make release` | **Deployed (Earlier revision)** | Single-VM Frankfurt deployment with Caddy + systemd + ufw + rollback (Sprints 8, 20) | Not updated for Sprints 21–25; Vultr credential rotation status still `OWNER_CONFIRMATION_REQUIRED` |
