# ADR 0024: Universal connectivity, capability discovery, plugin-delegated generation, and v1/v2 evidence compatibility

- **Date:** 2026-12-28
- **Status:** Accepted (Sprint 27)
- **Context:** Sprint 26 delivered deterministic procedural scenario generation, composable MCP
  faults, replay fidelity improvements, and live fault authorization, but left four architectural
  gaps blocking framework-neutral adoption:
  1. `scenarios/generator.py` and `scenarios/world_adapter.py` still contained hardcoded CRM and
     Job Queue profiles, seed data, and materializers.
  2. Generated scenarios could only execute against built-in reference scripts, not external
     `mb-agent/1` agents or external MCP consumers.
  3. No versioned public contract separated automatically discovered capabilities from
     owner-confirmed semantics, verification authority, or reusable environment descriptors.
  4. Real HTTP interoperability testing against Reeprov `0.2.0-beta.1` (`afeccdf`) revealed that
     closed `moody_blues.proxy_evidence.v1` receivers reject unknown fields, Sprint 26 fault kinds
     (`interrupted_workflow`, `partial_completion`), and Python 63-bit seeds exceeding JavaScript's
     `Number.MAX_SAFE_INTEGER` (`2^53 - 1`).

## Decision

1. **Versioned public connectivity contracts (`backend/moody_blues/contracts/connectivity.py`):**
   - `ExternalIntegrationContract` (`moody_blues.integration_contract.v1`)
   - `CapabilityDiscoveryReport` (`moody_blues.discovery.v1`) distinguishing `auto_discovered`,
     `developer_declared`, `owner_confirmed`, `runtime_observed`, and `unknown` provenance.
   - `EnvironmentCapabilityDescriptor` (`moody_blues.environment_descriptor.v1`) feeding directly
     into `generate_scenarios(...)`, validated with machine-readable issue codes and resolutions.
   - `VerificationContract` explicitly separating `verified_committed_state`,
     `observed_protocol_behavior`, `owner_assertion`, `agent_claim`, `simulated_replay_outcome`,
     and `insufficient_evidence`.
2. **Isolate world-specific generation behind `WorldPlugin`:** Move initial-state schemas,
   profiles, seed data generation, parameter validation, and trusted scenario materialization onto
   `WorldPlugin` implementations (`CrmPlugin`, `JobQueuePlugin`, `InventoryPlugin`). Keep
   `WorldDescriptor` unchanged so `crm_e44393a.json`, `WORLD_TIERS`, Sprint 6 manifest, and
   Sprint 19 benchmark spec stay byte-identical. Keep manual registration in `world/registry.py`;
   never permit dynamic imports or uploaded plugins.
3. **Prove third-world extensibility with `inventory` (`backend/moody_blues/world/inventory/`):**
   An Inventory Reservation World modeling finite SKU capacity, atomic stock decrements,
   insufficient-stock rejection, and stock-conservation invariants (`no_oversell`), verified by an
   independent SQLite `ReadOnlyInventoryView` verifier. Adding `inventory` required zero edits to
   `scenarios/generator.py`, `scenarios/world_adapter.py`, or `scenarios/validator.py`.
4. **Close external agent and headless MCP execution gaps without parallel engines:**
   - `execute_external_world_spec` executes generated world specs through `ExternalAgentTarget`
     (Docker sandbox only on CLI; zero uncontained CLI mode).
   - `execute_mcp_spec` compiles generated MCP specs via `compile_scenario_spec`, runs external
     consumers (Python, TypeScript/Node, or real agent frameworks such as PydanticAI) against
     `moody-blues proxy` over stdio (offline `--replay` default; `--allow-live-faults` for
     approved test servers), grades via `ProtocolOracle`, and supports 1-command reproduction.
5. **Evaluation of client-facing Streamable HTTP proxy:** Deferred. Streamable HTTP *upstream*
   connectivity is qualified end-to-end (`discover`, `proxy-init`, `--record`, `--replay`), while
   all tested local/CI consumers (Python FastMCP, TypeScript/Node JSON-RPC, PydanticAI
   `MCPToolset`) connect cleanly over stdio with strict per-process isolation and zero local
   network attack surface. Adding a client-facing HTTP proxy later requires explicit per-session
   bearer authentication, CSRF/origin checks, and session isolation so concurrent clients cannot
   cross-contaminate ledgers or fault counters.
6. **Strict `v1` preservation & explicit `v2` evidence bundle (`moody_blues.proxy_evidence.v2`):**
   - `build_bundle` produces strict `moody_blues.proxy_evidence.v1` compatible with closed v1
     receivers (Reeprov `0.2.0-beta.1`) and refuses v2-only fields/fault kinds rather than emitting
     malformed v1 payloads.
   - `build_bundle_v2` / `build_auto_bundle` emit explicit `moody_blues.proxy_evidence.v2` when
     Sprint 26/27 fault kinds (`interrupted_workflow`, `partial_completion`), `span > 1`,
     `trigger_condition`, `replay_upstream_error`, or `GeneratedScenarioMetadata` are present.
   - `derive_deterministic_seed` is bounded to 53-bit IEEE-754 safe integers (`<= 2^53 - 1`) for
     exact cross-language JSON interoperability.

## Consequences

- **Positive:** Any compatible Python SDK agent, MCP client (Python/TypeScript/Node), or
  MCP-capable agent framework (qualified with PydanticAI `2.85.0`) can be discovered, described,
  tested with procedurally generated scenarios, verified, and reproduced without modifying Moody
  Blues.
- **Preserved invariants:** Zero application-specific coupling (no IRIS/Reeprov/AAO in core);
  no dynamic world loading; no uncontained CLI sandbox bypass; strict Truth Oracle vs. Protocol
  Oracle separation; 100% live HTTP Reeprov `0.2.0-beta.1` v1 compatibility.
