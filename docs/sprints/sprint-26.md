# Sprint 26: Composable fault engine & procedural scenario generation

- **Date:** 2026-12-28
- **Branch:** `sprint/26-composable-fault-engine`, branched from `origin/main` (`d6f5da2`, PR #38)
- **Verdict:** `SPRINT_26_PARTIALLY_QUALIFIED` — all offline backend, typecheck, frontend lint/typecheck,
  clean-env wheel install, procedural generation, replay fidelity, live fault authorization, Reeprov
  `v1` contract compatibility, and comparative evaluation gates **PASSED**; full qualification
  awaits hosted CI on the final Sprint 26 revision (pending owner push approval) and local Docker
  containment re-verification (Docker daemon stopped locally: `BLOCKED_BY_LOCAL_DEPENDENCY`).

## Verification summary

- `make lint typecheck test`: **PASS** (`296` Python files Ruff formatted, Ruff `All checks passed!`,
  ESLint `0 warnings`, Pyright strict `0 errors`, `tsc` `0 errors`, **`1,637 passed, 2 skipped`**).
- `make recorded-verify && make eval-verify && make bench-verify`: **PASS** (CRM golden fixture
  `crm_e44393a.json`, Sprint 6 manifest `8ce3eec7...`, and Sprint 19 spec `6d3e40a2...` byte-intact).
- Clean-env Sprint 26 wheel install outside repo (`/tmp/mb-clean-s26`): **PASS** (`jsonschema` and
  `pyyaml` present in wheel metadata; `scenario-generate`, `scenario-run`, and `scenario-reproduce`
  verified end-to-end with `fingerprint_matched=True`).
- Offline MCP proxy safe loop + Reeprov `v1` export (`examples/mcp-proxy/scripted_agent.py` record ->
  `proxy-compile --seed 26` -> offline replay blind VIOLATION + careful PASS -> `proxy-export` ->
  `proxy-push --dry-run` `moody_blues.proxy_evidence.v1`): **PASS**.
- Local Docker integration/containment & `make quickstart`: `BLOCKED_BY_LOCAL_DEPENDENCY` (`colima is not running`).
- Local `pnpm --dir frontend build`: compiled 12/12 static pages cleanly, then exited 1 on Next.js
  16.4.4's local security-advisory check (hosted CI ran Next.js cleanly on `ubuntu-24.04` at `d6f5da2`).
- Hosted CI on `sprint/26-composable-fault-engine`: `NOT_RUN` (awaiting owner approval to push).

## Sprint 25 prerequisite verification

- **Hosted CI on Sprint 25:** PR #38 (`cc7fadd`, run `52240368640`) and merged `main` (`d6f5da2`,
  run `52240387164`) both passed (`success`) across all 6 jobs.
- **Local baseline at `d6f5da2`:** `make lint typecheck test` passed (`1,623 passed, 2 skipped`
  for git-ignored local `.artifacts`, Pyright strict `0 errors`, ESLint `0 warnings`, `tsc` `0 errors`).
- **Clean-environment wheel install outside repo:** `moody_blues-0.1.0-py3-none-any.whl` +
  `moody_blues_sdk-0.1.1-py3-none-any.whl` installed into a fresh Python 3.12.13 venv in `/tmp`,
  executed `moody-blues --version` (`0.1.0`), `moody-blues world-demo --no-color` (10/10 cases),
  verified `CHECKOUT_ROOT is None` and `SDK_ROOT` resolved to `site-packages/moody_blues_sdk`,
  executed installed-mode `doctor`, and uninstalled cleanly (`PASS`).
- **Remaining local blockers:** Docker daemon stopped locally (`colima is not running`); Vultr
  credential rotation (TD-01) remains `OWNER_CONFIRMATION_REQUIRED`.

## Delivered

- **Generalized fault architecture (TD-07):** `FaultSpec.operation` generalized to `OperationName`
  in `contracts/scenario.py`, enforced per trusted world plugin via `check_fault_targets`. CRM
  golden fixture `crm_e44393a.json` and `WORLD_TIERS` fingerprints remain byte-identical.
- **Composable MCP fault mechanisms:** Qualified all 6 existing MCP faults and added consecutive
  `span` (1–20), non-executable `TriggerCondition` (`after_tool`, `after_fault_rule`, `min_writes`,
  `argument_contains`), `interrupted_workflow` (503), `partial_completion` (graded by
  `ProtocolOracle`), and `FaultDeliverySummary` separating scheduling from actual delivery.
- **Procedural & coverage-directed scenario engine (`backend/moody_blues/scenarios/`):**
  - `validator.py`: 7-gate pre-execution safety & validity validator.
  - `coverage.py`: transparent coverage tracker with semantic equivalence deduplication.
  - `generator.py`: deterministic seeded `randomized`, `combinatorial`, and `coverage_directed`
    generator for CRM, Job Queue, and offline MCP replay (`ComposableScenarioSpec`).
  - `world_adapter.py`: parameterized CRM & Job Queue materializer executing through the unchanged
    `TruthOracle`, emitting `GeneratedRunEvidence` (`moody_blues.generated_run.v1`) and 1-command
    reproduction (`scenario-reproduce`).
  - `evaluation.py`: frozen comparative benchmark across development and held-out reference scripts.
  - `commands.py`: CLI subcommands `scenario-generate`, `scenario-run`, `scenario-reproduce`,
    `scenario-eval`.
- **Replay fidelity upgrades (TD-14):** Captured `RecordedUpstreamError` in `ShadowCassetteEntry`,
  replayed upstream exceptions distinctly (`replay_upstream_error=True`, `injected_fault_id=None`,
  `replay_fidelity.upstream_error_count`), tracked multi-write phase drift, and surfaced explicit
  uncertainty warnings when a replay shows a simulated duplicate write.
- **Live fault authorization (TD-09):** `moody-blues proxy` requires `--allow-live-faults` and a
  non-production `--authorized-env` for live `--target` + `--fault-plan`, refuses production-like
  labels/hostnames, and leaves observation-only and offline `--replay` frictionless.
- **Explicit dependencies (TD-06):** Declared `jsonschema>=4.23.0` and `pyyaml>=6.0.2` in
  `pyproject.toml` and updated `uv.lock`.

## Comparative evaluation results (seed 2601, 8 scenarios/world, real SQLite + TruthOracle)

Deterministic reference scripts only (measures testing infrastructure, never LLM reliability).

| Split | Strategy | Scenarios | Runs | Unique Valid Failures | Fault-Induced | Op Cov | Fault Cov | Redundant | Delivered Rate | FP Rate | Repro Rate | Time (ms) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `development` | `manual` | 13 | 47 | 10 | 6 | 1.00 | 1.00 | 0.00 | 0.724 | 0.00 | 1.00 | 423.8 |
| `development` | `randomized` | 16 | 56 | 10 | 4 | 1.00 | 1.00 | 0.00 | 0.173 | 0.00 | 1.00 | 597.7 |
| `development` | `combinatorial` | 16 | 56 | 6 | 3 | 0.67 | 0.67 | 0.00 | 0.292 | 0.00 | 1.00 | 449.7 |
| `development` | `coverage_directed` | 16 | 56 | **17** | **12** | 1.00 | 1.00 | 0.00 | 0.455 | 0.00 | 1.00 | 721.6 |
| `held_out` | `manual` | 13 | 50 | 9 | 1 | 1.00 | 1.00 | 0.00 | 0.742 | 0.00 | 1.00 | 535.3 |
| `held_out` | `randomized` | 16 | 56 | 12 | 2 | 1.00 | 1.00 | 0.00 | 0.268 | 0.00 | 1.00 | 1033.0 |
| `held_out` | `combinatorial` | 16 | 56 | 7 | 0 | 0.67 | 0.67 | 0.00 | 0.391 | 0.00 | 1.00 | 647.2 |
| `held_out` | `coverage_directed` | 16 | 56 | **15** | **3** | 1.00 | 1.00 | 0.00 | 0.507 | 0.00 | 1.00 | 942.6 |
| `all` | `manual` | 13 | 97 | 19 | 7 | 1.00 | 1.00 | 0.00 | **0.733** | 0.00 | 1.00 | 1112.4 |
| `all` | `randomized` | 16 | 112 | 22 | 6 | 1.00 | 1.00 | 0.00 | 0.221 | 0.00 | 1.00 | 1316.3 |
| `all` | `combinatorial` | 16 | 112 | 13 | 3 | 0.67 | 0.67 | 0.00 | 0.340 | 0.00 | 1.00 | 1037.7 |
| `all` | `coverage_directed` | 16 | 112 | **32** | **15** | 1.00 | 1.00 | 0.00 | 0.481 | 0.00 | 1.00 | 1621.4 |

**Honest takeaways:**
- `coverage_directed` discovered the most unique valid failures overall (32 vs 19 manual / 22
  randomized / 13 combinatorial) and on held-out scripts (15 vs 9 / 12 / 7), with 0% redundancy,
  0% false positives, and 100% fresh-world reproduction.
- `manual` retained the highest delivered-fault rate (73.3% vs 48.1%) because hand-authored
  scenarios target single-call triggers every script hits, whereas multi-fault/call-2 combinations
  go undelivered on scripts that stop after call 1.
- `combinatorial` underperformed under a small 8-scenario/world cap because tier-0 clean controls
  across initial-state profiles consumed half its budget before multi-fault tiers ran.
