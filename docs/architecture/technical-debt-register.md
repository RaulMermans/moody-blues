# Prioritized technical debt register

_Established in Sprint 25 (2026-12-28) from the full audit of `main` (`516b633`), Sprints 01–24,
ADRs 0001–0021, and [known-issues.md](../troubleshooting/known-issues.md)._

## Priority scale

- **P0 (Release / security blocker):** Blocks public developer-alpha release or leaves a security
  assumption unresolved.
- **P1 (High):** Directly impacts distribution, interoperability, reliability, or Sprint 26–28
  extensibility.
- **P2 (Medium):** Limits scope, ergonomics, or test coverage without breaking core guarantees.
- **P3 (Low):** Cleanup or future hardening beyond developer alpha.

## Register

| ID | Priority | Area | Description & evidence | Status in Sprint 25 | Target Sprint / Owner |
|---|---|---|---|---|---|
| TD-01 | **P0** | Security / Credentials | Vultr account (`VULTR_API_KEY`) and inference (`MOODY_VULTR_API_KEY`) key rotation after 2026-11-05 iCloud exposure remains `OWNER_CONFIRMATION_REQUIRED` ([key-rotation.md](../security/key-rotation.md)). | **Open (Owner)** — documented in release checklist | Owner before alpha release |
| TD-02 | **P0** | Release / Validation | Independent human developer acceptance test (`INDEPENDENT_DEVELOPER_ACCEPTANCE`) has never been executed ([independent-acceptance.md](../testing/independent-acceptance.md)). | **Open (Human)** | Sprint 30 / Owner |
| TD-03 | **P1** | Distribution / Packaging | `external/bundle.py` required checkout-relative `sdk/python/moody_blues_sdk`, failing in wheel installs outside a repo. | **Fixed in Sprint 25** (`_default_sdk_root()` falls back to installed `moody_blues_sdk`) | Closed (verify full wheel runtime in CI) |
| TD-04 | **P1** | Distribution / Packaging | `explorer/paths.py` and `cli.py` resolved `REPO_ROOT` via `parents[3]`/`parents[2]`, pointing into `site-packages` when installed from a wheel. | **Fixed in Sprint 25** (`CHECKOUT_ROOT` detection + `Path.cwd()` fallback + installed-mode `doctor`) | Closed |
| TD-05 | **P1** | Distribution / Packaging | `moody_blues-0.1.0.tar.gz` sdist bundled the entire repo (37.6 MB including docs/frontend/evidence). | **Fixed in Sprint 25** (`[tool.hatch.build.targets.sdist]` → 360 KB) | Closed |
| TD-06 | **P1** | Distribution / Dependencies | `jsonschema` (imported in `mcp_proxy/synthesis.py`) and `pyyaml` (optional in `mcp_proxy/compiler.py`) are not explicitly declared in `pyproject.toml`; `moody-blues` does not declare `moody-blues-sdk` as a runtime dependency or extra. Requires `uv lock` with network access. | **Open** (deferred to avoid breaking `uv sync --frozen` offline) | Sprint 26 / 30 |
| TD-07 | **P1** | Dynamic Scenarios / Worlds | `FaultSpec.operation` in `contracts/scenario.py` is a closed `Literal["create_customer", "submit_job", "read"]`; adding a third world or generic multi-operation fault targeting requires editing core contracts. | **Documented** in composable scenario architecture | Sprint 26 |
| TD-08 | **P1** | Dynamic Scenarios / Compiler | `mcp_proxy/compiler.py` had fixed call triggers (`1`/`2`) and no seed or procedural schedule generation. | **Foundation added in Sprint 25** (`ComposableScenarioSpec`, `seed`, `trigger_overrides`, `compile_scenario_spec`) | Sprint 26 (procedural generator) |
| TD-09 | **P1** | Safety / Live MCP Proxy | `moody-blues proxy --target <live> --fault-plan <plan>` permits live fault injection without an explicit authorization flag (relies on operator discipline and docs). | **Contract gate added** in `ComposableScenarioSpec`; CLI flag deferred to avoid breaking Sprint 22–24 tests | Sprint 26 |
| TD-10 | **P1** | Reliability / Docker | KI-80: `test_evidence_names_the_real_environment` failed once in CI (`open_session` raised `SandboxError`, root cause unknown; diagnostic logging added in Sprint 20). | **Open (Monitoring)** | Sprint 26 / 30 |
| TD-11 | **P1** | Security / Isolation | Containers share the host kernel (`runc`). Hosted containment of long-lived external agent sessions (`DockerSandboxSession`) has not been executed on the Vultr VM; gVisor/Kata not evaluated. | **Open (Documented)** | Sprint 30 |
| TD-12 | **P1** | Security / Evidence | Evidence bundles (`evidence.json`, `ProxyEvidenceBundle`) are hash-chained/content-hashed, not cryptographically signed; detects corruption/casual edits, not a determined local forger. | **Open (Documented)** | Sprint 29 |
| TD-13 | **P1** | Investigator Effectiveness | Autonomous Investigator showed `NO_DEMONSTRATED_ADVANTAGE` (Sprint 6) and `INCONCLUSIVE` / inferior failure discovery at 18× time (Sprint 19), with 25/40 conclusions contradicting the Oracle. | **Re-documented & protocol defined** ([future-evaluation-protocol.md](../evaluations/future-evaluation-protocol.md)) | Sprint 28 |
| TD-14 | **P2** | MCP Proxy Replay | Replay does not record upstream exceptions (e.g., timeouts), does not record/fault MCP resources or prompts, and a replayed read after a repeated write still reflects only one recorded write. | **Open (Documented)** | Sprint 26 / 27 |
| TD-15 | **P2** | MCP Proxy API Access | `/api/mcp-proxy/compile` and `/verify` are bound to loopback and not routed on the hosted demo; external control planes on another host require operator-configured reverse proxy / TLS. | **Open (Documented)** | Sprint 27 / 29 |
| TD-16 | **P2** | External Agent Connectivity | External agents in Docker sandboxes are restricted to Python 3.12 stdlib-only (`mb-agent/1`); no language-neutral HTTP/MCP target harness or third-party framework adapter exists outside MCP proxy. | **Architecture documented** ([agent-integration-architecture.md](agent-integration-architecture.md)) | Sprint 27 |
| TD-17 | **P2** | World Contract Maturity | `mb-world/1` has only two similar single-write worlds (CRM and Job Queue) and static source registration. | **Open (Alpha)** | Sprint 26 / 27 |
| TD-18 | **P2** | Developer Experience | `scripts/check-prereqs.sh` and `cli.doctor` ran `pnpm --version` from repo root, causing corepack to walk up parent directories (EPERM in restricted sandboxes / wrong `packageManager` in parent dirs; KI-86). | **Fixed in Sprint 25** (`pnpm --dir frontend --version`) | Closed |
| TD-19 | **P2** | Documentation Drift | `README.md` and `docs/compatibility.md` lagged Sprints 21–24 (omitted MCP proxy, `ProtocolOracle`, `moody_blues.proxy_evidence.v1`). | **Fixed in Sprint 25** | Closed |
| TD-20 | **P2** | Security / Auth & Bootstrap | Single shared operator token (no per-user attribution; restart needed to rotate); global in-process rate limiter; KI-49 (`bootstrap.sh` passes initial token via `sed`). | **Open (Low risk on single-operator VM)** | Sprint 29 / 30 |
| TD-21 | **P2** | Accessibility / Platforms | Human screen-reader audit `NOT_RUN`; Windows/WSL2, macOS Intel, Docker Desktop, OrbStack, and physical Linux bare-metal installs `NOT_RUN`. | **Open (Documented)** | Sprint 30 |
| TD-22 | **P3** | Spend Ledger | Spend ledger is an application-side estimate at assumed ceiling prices, not a provider-enforced billing cap. | **Open (By design; provider limitation)** | Ongoing |
| TD-23 | **P3** | Hosted Live External LLM | No real hosted LLM (Vultr) has yet driven an external agent end-to-end (`external_agent` + `live_provider`). | **Open (Needs spend approval)** | Sprint 28 / 30 |
