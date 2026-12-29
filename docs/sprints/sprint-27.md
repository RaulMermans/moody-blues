# Sprint 27: Universal connectivity & environment discovery

- **Date:** 2026-12-28
- **Branch:** `sprint/27-universal-connectivity-discovery`, branched from `origin/main` (`5401a7b`, PR #39)
- **Verdict:** `SPRINT_27_PARTIALLY_QUALIFIED` — all offline discovery, descriptor, third-world
  extensibility, external agent execution (via in-repo process double), headless MCP execution
  (Python, TypeScript/Node, PydanticAI `2.85.0`), Streamable HTTP upstream, trace-aware 3-world
  comparative evaluation, security/isolation, and **live HTTP Reeprov `0.2.0-beta.1` (`afeccdf`)**
  interoperability checks **PASSED**; full qualification awaits hosted CI passing on the final
  Sprint 27 revision (including Docker sandbox containment on `ubuntu-24.04`) after owner push
  approval.

## Baseline verification (`5401a7b`)

- Hosted GitHub Actions CI on `main` (`5401a7b`, run `52251806789`): **PASS** (all 6 jobs).
- Local Docker daemon: `BLOCKED_BY_LOCAL_DEPENDENCY` (`colima is not running`).
- Vultr credential rotation (TD-01): `OWNER_CONFIRMATION_REQUIRED`.

## Delivered

- **Versioned connectivity, discovery & verification contracts (`contracts/connectivity.py`,
  `connectivity/discovery.py`, `connectivity/commands.py`):**
  - `ExternalIntegrationContract` (`moody_blues.integration_contract.v1`),
    `CapabilityDiscoveryReport` (`moody_blues.discovery.v1`),
    `EnvironmentCapabilityDescriptor` (`moody_blues.environment_descriptor.v1`),
    and `VerificationContract` separating committed state, protocol behavior, owner assertions,
    agent claims, simulated replay outcomes, and insufficient evidence.
  - CLI commands: `discover`, `descriptor-init`, `descriptor-validate`.
  - Static JSON schema safety validation (`validate_discovered_schema`) refusing dangerous keys,
    excessive nesting, and oversized schemas.
- **Plugin-delegated scenario generation (zero world hardcoding in `scenarios/`):**
  - Moved CRM and Job Queue initial-state schemas, profiles, seed data, parameter validation, and
    materialization onto `WorldPlugin`.
  - `scenarios/generator.py`, `scenarios/validator.py`, and `scenarios/world_adapter.py` now
    consume `EnvironmentCapabilityDescriptor` and `WorldPlugin` generically with zero hardcoded
    world names. CRM golden fixture `crm_e44393a.json` and `WORLD_TIERS` remain byte-identical.
- **Third-world extensibility proof — Inventory Reservation World (`world/inventory/`):**
  - Models finite SKU stock (`total_qty`, `available_qty`, `reserved_qty`), atomic stock decrement,
    `insufficient_stock` rejection, idempotency via `reservation_key`, and stock-conservation
    verification (`no_oversell`) via `ReadOnlyInventoryView`.
  - Standalone SDK-only external agent in `examples/inventory-agent/`.
- **External agent & headless MCP generated scenario execution:**
  - `execute_external_world_spec` (`world_adapter.py`) executes generated world specs through
    `ExternalAgentTarget` (Docker-only on CLI, zero uncontained bypass).
  - `execute_mcp_spec` (`mcp_runner.py`) compiles generated MCP specs via `compile_scenario_spec`,
    runs external consumers over stdio against `moody-blues proxy`, grades via `ProtocolOracle`,
    and reproduces failures with `scenario-reproduce`.
- **Cross-language & real-framework connectivity qualification:**
  - Python SDK (`mb-agent/1`), Python MCP (`scripted_agent.py`), TypeScript/Node.js MCP
    (`examples/mcp-ts-consumer/consumer.ts` + `consumer.mjs`), real `pydantic-ai 2.85.0`
    (`examples/mcp-proxy/pydantic_ai_consumer.py` with `MCPToolset` + `FunctionModel`), and
    Streamable HTTP upstream MCP (`discover`, `proxy-init`, `--record`).
- **Trace-aware generation & execution-grounded coverage (`coverage.py`, `evaluation.py`):**
  - Separated planned coverage, executed operation coverage, delivered fault coverage, verified
    outcome coverage, undelivered scenarios, fault-induced failures, and baseline agent defects.
  - Removed ungrounded false-positive rate claim (`false_positive_rate: None`,
    `oracle_invariant_backed_rate: 1.0`).
  - `trace_aware` improved delivered-fault rate from `0.550` -> `0.727` overall (`0.586` -> `0.798`
    on held-out scripts) and reduced undelivered scenarios from `26.2%` -> `6.4%` (`3.2%` held-out).
- **Live HTTP Reeprov `0.2.0-beta.1` (`afeccdf`) interoperability & v1/v2 versioning:**
  - Discovered and fixed a real Python/JS cross-language JSON bug: `derive_deterministic_seed`
    generated 63-bit ints exceeding `Number.MAX_SAFE_INTEGER` (`2^53 - 1`), rejected by Zod's
    strict integer check in Reeprov. Bounded seeds to 53-bit IEEE-754 safe integers.
  - Preserved strict `moody_blues.proxy_evidence.v1` compatibility and added explicit
    `moody_blues.proxy_evidence.v2` (`ProxyEvidenceBundleV2`) for Sprint 26/27 fault kinds,
    `span > 1`, `trigger_condition`, `replay_upstream_error`, and `GeneratedScenarioMetadata`.
