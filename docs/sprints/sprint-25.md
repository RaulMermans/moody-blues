# Sprint 25: Foundation, distribution & extensible resilience architecture

- **Date:** 2026-12-28
- **Branch:** `sprint/25-foundation-distribution`, branched from `main` (`516b633`, PR #37)
- **Status / Verdict:** `SPRINT_25_PARTIALLY_QUALIFIED` (foundation, contracts, packaging fixes,
  documentation, and SDK clean-env qualification completed; full backend pytest/pyright/Docker/E2E
  and hosted CI await online dependency sync, running Docker daemon, and approved branch push)

## Outcome

- **Baseline audit & governance:** Audited `main` (`516b633`), `AGENTS.md`, all 24 previous sprint
  records, ADRs 0001–0021, security docs, and known issues. Published the
  [Canonical Capability Registry](../architecture/capability-registry.md) and
  [Prioritized Technical Debt Register](../architecture/technical-debt-register.md).
- **Composable scenario foundation ([ADR 0022](../adr/0022-composable-scenario-foundation.md)):**
  - Added seven-part `ComposableScenarioSpec` (`moody_blues.scenario_spec.v1`) and
    `derive_deterministic_seed` in `backend/moody_blues/contracts/scenario_composition.py`,
    enforcing Truth Oracle vs. Protocol Oracle boundaries, collision-free fault schedules, and
    explicit live fault authorization.
  - Extended `mcp_proxy/compiler.py` with backward-compatible `seed`, `trigger_overrides`, and
    `compile_scenario_spec()` plus `moody-blues proxy-compile --seed` without breaking historical
    `plan_id`s or introducing a parallel engine.
  - Documented the 9-point readiness audit in
    [Dynamic Scenario Architecture](../architecture/dynamic-scenario-architecture.md).
- **Framework-neutral integration architecture:** Confirmed zero IRIS, Reeprov, or AAO coupling in
  `backend/moody_blues/` and `sdk/python/`. Documented the 7-part contract in
  [Agent Integration Architecture](../architecture/agent-integration-architecture.md).
- **Distribution fixes & artifacts:**
  - Fixed `external/bundle.py` (`_default_sdk_root()`) to discover an installed `moody_blues_sdk`
    package outside a repository checkout while preserving monkeypatchable `SDK_ROOT` tests.
  - Fixed `explorer/paths.py` (`CHECKOUT_ROOT`) and `cli.py` (`--version`, installed-package
    `doctor` mode) so wheel installs never resolve paths inside `site-packages`.
  - Fixed `pyproject.toml` sdist packaging (`[tool.hatch.build.targets.sdist]`): shrunk
    `moody_blues-0.1.0.tar.gz` from **37.6 MB** to **360 KB** (99% reduction) with zero `uv.lock`
    drift (`uv lock --check --offline` passes).
  - Fixed `scripts/check-prereqs.sh` and `cli.doctor` to invoke `pnpm --dir frontend --version`
    (KI-86), resolving corepack parent-directory EPERM errors.
  - Added non-root `infra/docker/Dockerfile.backend` and
    [Developer-Alpha Release Checklist](../release/developer-alpha-checklist.md).
- **Reeprov Sprint 33 interoperability regression:** Added `tests/unit/test_reeprov_interop.py`
  covering `moody_blues.proxy_evidence.v1` PASS, VIOLATION, INCONCLUSIVE, export, simulated HTTP
  ingestion with Bearer auth, redaction, cassette refusal, external evidence attribution, and
  application-neutrality guards.
- **Investigator assessment & forward roadmap:** Documented the
  [Future Evaluation Protocol](../evaluations/future-evaluation-protocol.md) and
  [Sprints 26–30 Roadmap](../architecture/roadmap-sprint-26-30.md).
- **Documentation sync:** Updated `README.md`, `docs/compatibility.md`, `docs/README.md`,
  `CHANGELOG.md`, `AGENTS.md`, and `docs/troubleshooting/known-issues.md`.

## Verification summary (local offline sandbox)

| Check | Status | Notes |
|---|---|---|
| `ruff format --check backend tests sdk examples` | `PASS` | All Python files formatted |
| `ruff check` on all modified/added Python files | `PASS` | 0 warnings/errors |
| `python3.12 -m py_compile` on all modified/added files | `PASS` | Clean Python 3.12 syntax |
| `uv lock --check --offline` | `PASS` | 87 packages resolved, zero drift |
| `scripts/check-prereqs.sh --no-docker` | `PASS` | macOS arm64, uv, node 20.20, pnpm 10.26, 53 GiB free |
| `uv build --offline` (backend + SDK wheels & sdists) | `PASS` | `moody_blues` 464 KB whl / 360 KB sdist; `moody_blues_sdk` 9.5 KB whl / 7.4 KB sdist |
| Clean Python 3.12 venv install/run/uninstall of `moody-blues-sdk` (wheel & sdist) | `PASS` | Real `mb-agent/1` stdio handshake & tool call outside repo |
| `CarefulAgent` vs `UnsafeAgent` stdlib `mb-agent/1` contrast (Python 3.12) | `PASS` | Careful: 1 commit; Unsafe: 2 commits (stdlib harness, not Docker Oracle) |
| `ComposableScenarioSpec` Pydantic validation sanity checks | `PASS` | Validated on local Python 3.11 + Pydantic 2.12.5 |
| Full `make test`, `make typecheck`, `make build` | `BLOCKED_BY_LOCAL_DEPENDENCY` | `.venv` and `frontend/node_modules/.bin` require online `uv sync` / `pnpm install` |
| Docker containment, `make quickstart`, `Dockerfile.backend` build | `BLOCKED_BY_LOCAL_DEPENDENCY` | Local Docker daemon stopped; socket inaccessible in sandbox |
| Hosted GitHub Actions CI & live Reeprov Sprint 33 cross-repo run | `NOT_RUN` | Branch not pushed without owner approval; Reeprov repo not in workspace |
