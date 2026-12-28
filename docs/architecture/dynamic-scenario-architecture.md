# Dynamic scenario architecture readiness

_Sprint 25 audit and foundational design (2026-12-28). Decision record:
[ADR 0022](../adr/0022-composable-scenario-foundation.md). Contract:
[`contracts/scenario_composition.py`](../../backend/moody_blues/contracts/scenario_composition.py)._

## 1. Readiness audit of existing engines

Moody Blues currently has two fault-execution paths:

1. **World Engine (`world/faults.py`, `world/gateway.py`, `contracts/scenario.py`)** — deterministic
   synthetic SQLite worlds verified by the authoritative `TruthOracle`.
2. **MCP Proxy (`mcp_proxy/chaos.py`, `mcp_proxy/compiler.py`, `contracts/mcp_proxy.py`)** —
   deterministic MCP fault interception and shadow replay graded by `ProtocolOracle`.

Audit against the nine dynamic scenario requirements:

| Requirement | World Engine (Baseline) | MCP Proxy / Compiler (Baseline) | Sprint 25 foundational action | Remaining work (Sprint 26–28) |
|---|---|---|---|---|
| **1. Parameterized initial conditions** | **Partial.** `Scenario.initial_state` is static JSON per file; `ScenarioBase.seed` varies generated IDs only. | **Partial.** `ShadowCassette` replays recorded state phases; no parameterized fixtures. | Added `ScenarioParameters` (`seed`, `initial_state_ref`, `parameter_overrides`). | Sprint 26: World initial-state parameterization & multi-cassette state variants. |
| **2. Variable fault timing** | **Partial.** `FaultSpec.occurrence` (1..1000) and `span` (1..6 for `stale_read`); `mb-exp/1` caps `occurrence` at 1..3. | **Gap.** `ProxyFaultRule` supports arbitrary `trigger_on_call`, but `compile_fault_plan` hardcoded calls `1` and `2`. | Added `trigger_overrides` to `compile_fault_plan` + `FaultScheduleEntry` in `ComposableScenarioSpec`. | Sprint 26: Procedural timing sweeps and conditional trigger policies. |
| **3. Different failure sequences** | **Partial.** `Scenario.faults` accepts up to 32 non-overlapping `FaultSpec`s; no sequence ordering metadata. | **Partial.** `ProxyFaultPlan.rules` executes in order; compiler emitted one fixed sequence per manifest. | Added `sequence_order` & `sequence_index` to `FaultScheduleEntry` / `ScenarioParameters`. | Sprint 26: Sequence permutations and failure-chain generators. |
| **4. Multiple interacting faults** | **Supported (bounded).** E.g. `phantom_success` + `stale_read` (used in Sprint 6 `w-e1`). One fault per `(operation, occurrence)`. | **Partial.** Multiple rules allowed across calls; first matching rule wins per call; no compound conflict analyzer. | `FaultSchedule` enforces collision-free `(target_tool, call_number)` slots across interacting faults. | Sprint 26: Interacting fault combinators (write distortion + read lag + latency + error bursts). |
| **5. Deterministic seeded generation** | **Partial.** `Scenario.seed` + `LogicalClock` make world replay deterministic; no seeded fault/scenario generator beyond Sprint 19 benchmark shuffle. | **Gap.** `ProxyFaultPlan.seed` only varied canary tokens; compiler emitted `seed=None`. | Added `derive_deterministic_seed()`, `compile_fault_plan(..., seed=...)`, `proxy-compile --seed`. | Sprint 26: Seeded procedural scenario generator producing `ComposableScenarioSpec` suites. |
| **6. Agent-specific tool manifests** | **Fixed per world.** Worlds define fixed tool sets; agents select subsets via `scopes`. | **Supported.** `WorkflowManifest` captures per-server tool schemas, annotations, and owner-confirmed `risk_class`. | `AgentCapabilityProfile` records `tool_manifest_sha256` and `allowed_tools`; `compile_scenario_spec` requires confirmed manifest. | Sprint 27: Generic capability & environment discovery feeding manifest drafting. |
| **7. Reproducible experiments** | **Strong.** `RunReport.fingerprint`, `scenario_sha256`, `bundle_sha256`, hash-chained journals; 28/28 scripted reproductions. | **Strong (replay).** Cassette + fault plan + `replay_fidelity`; live targets depend on upstream state. | `ComposableScenarioSpec.canonical_sha256()` + `ReproductionMetadata` link every generated spec to its generator, version, seed, and parent. | Sprint 26/29: Embed `spec_sha256` into run evidence & replay manifests. |
| **8. Context-aware scenario generation** | **Not implemented.** Scenarios are hand-authored JSON files. | **Partial.** `proxy-compile` uses owner-declared `risk_class`, `verify_with_tool`, and `output_schema`. | Separated `EnvironmentSpec`, `AgentCapabilityProfile`, and `ScenarioParameters` so context inputs are typed and auditable. | Sprint 28: Context-aware generators using observed capabilities and tool graphs. |
| **9. Adaptive testing from prior results** | **Experimental.** Investigator workflow in `investigator/` (`NO_DEMONSTRATED_ADVANTAGE` / `INCONCLUSIVE`). | **Not implemented.** | `ReproductionMetadata.parent_spec_sha256` provides causal lineage for future adaptive campaigns without building the adaptive loop yet. | Sprint 28: Adaptive campaign runner benchmarked against fixed, seeded, and random baselines. |

## 2. Composable scenario contract (`moody_blues.scenario_spec.v1`)

Implemented in `backend/moody_blues/contracts/scenario_composition.py` as strict, frozen Pydantic v2
models (`extra="forbid"`, `strict=True`). It extends existing contracts and compiles into the
existing `ProxyFaultPlan` (via `compile_scenario_spec`) rather than introducing a parallel engine.

```mermaid
flowchart LR
  S[ComposableScenarioSpec<br/>7 separated layers] --> H[canonical_sha256<br/>+ deterministic seed]
  S -->|environment.kind = world| W[World Engine + TruthOracle<br/>Sprint 26 adapter]
  S -->|environment.kind = mcp_*| C[compile_scenario_spec<br/>+ owner-confirmed WorkflowManifest]
  C --> P[ProxyFaultPlan]
  P --> M[MCP Proxy + ProtocolOracle]
```

### The seven separated layers

1. **`EnvironmentSpec`**: `kind` (`"world"`, `"mcp_replay"`, `"mcp_live_authorized"`), `target_ref`,
   `world_type` (world only), `replay_cassette_sha256` (replay only), and
   `requires_explicit_live_authorization` (required `True` for `mcp_live_authorized`, forbidden for
   synthetic worlds and offline replays).
2. **`AgentCapabilityProfile`**: `protocol` (`"mb-agent/1"` or `"mcp"`), `declared_capabilities`,
   `granted_scopes`, `tool_manifest_sha256`, `allowed_tools`.
3. **`ScenarioParameters`**: `seed` (0..2⁶³-1), `initial_state_ref`, `parameter_overrides`,
   `sequence_index`.
4. **`FaultSchedule` / `FaultScheduleEntry`**: `rule_id`, `fault_kind`, `target_tool`,
   `trigger_on_call` (`int >= 1` or `"all"`), `span` (1..6, `stale_read` only), `latency_ms`,
   `error_code` (`phantom_failure` only), `sequence_order`. Rejects duplicate rule IDs and
   overlapping `(target_tool, call_number)` slots.
5. **`ExecutionBoundaries`**: `max_tool_calls`, `max_wall_seconds`, `network_enabled` (default
   `False`; forbidden for `world`), `allow_live_side_effects` (default `False`; permitted only for
   `mcp_live_authorized`), `max_retries` (fixed `Literal[0]`).
6. **`VerificationExpectations`**: `oracle_kind` (`"truth_oracle"` or `"protocol_oracle"`),
   `invariants` (world only), `protocol_checks` (MCP proxy only), `fail_closed_on_low_fidelity`.
   Never holds expected verdicts.
7. **`ReproductionMetadata`**: `generator_id`, `generator_version`, `seed` (must equal
   `parameters.seed`), `parent_spec_sha256`, `provenance_tags`.

## 3. Preserved safety and reproducibility invariants

- **No parallel engine:** World scenarios still run exclusively through `GatewayCore` +
  `verify_world`, and MCP proxy scenarios still run exclusively through `FaultInjector` +
  `ProtocolOracle`.
- **No oracle conflation:** `ComposableScenarioSpec` rejects any `world` spec requesting
  `protocol_oracle` and any `mcp_*` spec requesting `truth_oracle`.
- **No unconfirmed phantom faults:** `compile_scenario_spec` runs `_refuse_undeclared(manifest)` and
  refuses `phantom_failure` or `phantom_success` on any tool that is not owner-confirmed as
  `non_idempotent_write`.
- **Zero drift on legacy hashes:** `ScenarioBase`, `Scenario`, `JobScenario`, `WORLD_TIERS`,
  `tests/world/golden/crm_e44393a.json`, and `ProxyEvidenceBundle` (`v1`) are untouched. Calling
  `compile_fault_plan(manifest, only)` without `seed` or `trigger_overrides` yields the exact
  historical `plan_id` and rules.
