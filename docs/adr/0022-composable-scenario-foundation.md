# ADR 0022: Composable scenario foundation and distribution packaging

- **Date:** 2026-12-28
- **Status:** Accepted (Sprint 25)
- **Context:** Sprints 01–24 established two fault-injection paths (synthetic SQLite worlds with
  `TruthOracle`, and the MCP proxy with `ProtocolOracle`) plus a stdlib-only Python SDK. Before
  building procedural scenario generation (Sprint 26) and universal connectivity (Sprint 27), Moody
  Blues needed (1) a composable scenario contract that supports parameterized, seeded, multi-fault
  scenarios without rewriting functioning engines, and (2) clean-environment installability outside
  a git checkout.

## Decision

1. **Extend existing contracts via `ComposableScenarioSpec` (`moody_blues.scenario_spec.v1`)** in
   `backend/moody_blues/contracts/scenario_composition.py`, separating environment, agent
   capabilities, parameters, fault schedule, execution boundaries, verification expectations, and
   reproduction metadata.
2. **Do not create a parallel execution engine.** Keep `GatewayCore` / `verify_world` for synthetic
   worlds and `FaultInjector` / `ProtocolOracle` for the MCP proxy. Bridge the new contract into the
   existing MCP compiler via `compile_scenario_spec` and additive `seed` / `trigger_overrides`
   parameters on `compile_fault_plan` that preserve historical output byte-for-byte when omitted.
3. **Preserve every safety and truth boundary in schema validation:**
   - `world` specs require `truth_oracle` and `network_enabled=False`.
   - `mcp_*` specs require `protocol_oracle` and cannot claim committed-state invariants.
   - `mcp_live_authorized` requires `requires_explicit_live_authorization=True`; synthetic worlds
     and offline replays refuse `allow_live_side_effects=True`.
   - `compile_scenario_spec` enforces owner confirmation (`confirmed=True`, `non_idempotent_write`)
     before compiling phantom faults.
4. **Make wheel and sdist artifacts self-contained outside a git checkout:**
   - Restrict `[tool.hatch.build.targets.sdist]` in `pyproject.toml` to backend source and license
     metadata (reducing sdist size from 37.6 MB to ~360 KB without altering `uv.lock`).
   - Resolve `SDK_ROOT` in `external/bundle.py` from the checkout first, then from an installed
     `moody_blues_sdk` package via `importlib.util.find_spec`.
   - Detect checkout vs. installed-package mode in `explorer/paths.py` (`CHECKOUT_ROOT`) so
     installed runs fall back to `Path.cwd()` instead of `site-packages`, and `moody-blues doctor`
     treats checkout-only frontend tooling as optional outside a checkout.
   - Add `moody-blues --version` and a non-root `infra/docker/Dockerfile.backend`.

## Consequences

- **Positive:** Sprint 26 procedural generators can emit typed, hashable `ComposableScenarioSpec`
  objects with deterministic SHA-256 seeds (`derive_deterministic_seed`) and compile them directly
  into existing fault plans. Both `moody-blues` and `moody-blues-sdk` build clean, small artifacts
  that install outside a repository checkout.
- **Negative / Deferred:** Explicit `jsonschema` and `pyyaml` dependency declarations in
  `pyproject.toml` (and an optional `sdk` extra) require refreshing `uv.lock` with network access
  and are tracked as TD-06. World-side execution of `ComposableScenarioSpec` (generalizing
  `FaultSpec.operation` beyond its closed literal) is deferred to Sprint 26 (TD-07).
- **Zero regression risk to frozen evidence:** `ScenarioBase`, `WORLD_TIERS`,
  `tests/world/golden/crm_e44393a.json`, and `moody_blues.proxy_evidence.v1` are unchanged.
