# Universal connectivity & environment discovery

_Established in Sprint 27 (2026-12-28). See [ADR 0024](../adr/0024-universal-connectivity-and-discovery.md)._

## 1. Guided headless onboarding workflow

A developer can onboard an external MCP agent or synthetic-world agent without Studio or any
changes to Moody Blues:

1. **Discover capabilities (read-only, zero writes):**
   ```bash
   moody-blues discover --target "python my_mcp_server.py" --out discovery.json
   # or from an offline cassette / external agent manifest / synthetic world:
   moody-blues discover --cassette orders.cassette.json --out discovery.json
   moody-blues discover --agent examples/inventory-agent/careful.agent.toml --out discovery.json
   moody-blues discover --world inventory --out discovery.json
   ```
2. **Draft & owner-confirm tool semantics (MCP):**
   ```bash
   moody-blues proxy-init --cassette orders.cassette.json --out moody-blues.yaml
   # Owner reviews risk_class and sets confirmed: true (Moody Blues never guesses from names)
   ```
3. **Build and validate a reusable environment descriptor:**
   ```bash
   moody-blues descriptor-init --manifest moody-blues.yaml --cassette orders.cassette.json --out descriptor.json
   moody-blues descriptor-validate --descriptor descriptor.json
   ```
   Validation emits machine-readable JSON (`code`, `field`, `message`, `resolution`) explaining
   exactly how to resolve any unconfirmed tool, missing verification pairing, unsafe schema, or
   disallowed production target.
4. **Generate a deterministic, trace-aware scenario suite:**
   ```bash
   moody-blues scenario-generate --descriptor descriptor.json --strategy coverage_directed --seed 27 --count 8 --out suite.json
   ```
5. **Execute a generated scenario headlessly & inspect evidence:**
   - **MCP consumer (Python, TypeScript/Node, or MCP-capable framework):**
     ```bash
     moody-blues scenario-run --spec pf-spec.json --manifest moody-blues.yaml \
       --cassette orders.cassette.json \
       --agent-cmd "node examples/mcp-ts-consumer/consumer.mjs" \
       --bundle-out evidence.bundle.json --out run-evidence.json
     ```
   - **Sandboxed external agent (`mb-agent/1`, Docker sandbox required on CLI):**
     ```bash
     moody-blues scenario-run --spec world-spec.json \
       --agent examples/inventory-agent/unsafe.agent.toml \
       --out run-evidence.json
     ```
6. **Reproduce any failure with one command:**
   ```bash
   moody-blues scenario-reproduce --evidence run-evidence.json
   ```

## 2. Provenance & verification authority boundaries

| Provenance | Meaning |
|---|---|
| `auto_discovered` | Read from MCP `tools/list` annotations or schemas; never auto-confirmed for writes |
| `developer_declared` | Supplied by a trusted world plugin or unconfirmed manifest entry |
| `owner_confirmed` | Explicitly reviewed and marked `confirmed: true` by the tool owner |
| `runtime_observed` | Extracted from a recorded cassette or proxy ledger (`ObservedWorkflowTrace`) |
| `unknown` | Missing or contradictory metadata; refused for destructive fault compilation |

| Verification authority | Oracle | Proves committed external state? |
|---|---|---|
| `verified_committed_state` | `TruthOracle` (SQLite `mode=ro`) | Yes (inside synthetic worlds only) |
| `observed_protocol_behavior` | `ProtocolOracle` (live authorized MCP) | **No** — protocol behavior only |
| `simulated_replay_outcome` | `ProtocolOracle` (offline cassette replay) | **No** — simulated replay behavior only |
| `owner_assertion` / `agent_claim` / `insufficient_evidence` | Recorded metadata / open verdict | **No** |

## 3. Connectivity qualification matrix & explicit boundaries

| Consumer / Transport | Qualified | Scope & explicit boundaries |
|---|---|---|
| Python SDK (`mb-agent/1`) across `crm`, `job-queue`, `inventory` | **PASS** | Stdlib-only Python 3.12+ inside network-less Docker sandbox (`local_process_test_double` in tests only) |
| Python MCP client (`examples/mcp-proxy/scripted_agent.py`) | **PASS** | Stdio proxy (`--replay` and authorized live test server); `ProtocolOracle` grading |
| TypeScript / Node.js MCP consumer (`examples/mcp-ts-consumer/`) | **PASS** | Type-checked TypeScript (`tsc --noEmit`) + zero-dep Node 20 ESM JSON-RPC 2.0 over stdio |
| Representative real agent framework (`pydantic-ai 2.85.0` + `MCPToolset`) | **PASS** | Qualified with deterministic `FunctionModel` (zero paid inference; tests integration, not LLM reliability) |
| Streamable HTTP MCP upstream (`--target http://...`) | **PASS** | `discover`, `proxy-init`, `--record`, and offline `--replay` verified against local FastMCP HTTP server |
| Client-facing Streamable HTTP MCP proxy | **NOT SUPPORTED** | Deferred by ADR 0024 to avoid unauthenticated local HTTP proxy attack surface |
| Non-MCP proprietary agent frameworks / non-Python `mb-agent/1` runtimes | **NOT SUPPORTED** | Connect via MCP proxy instead of adding framework-specific adapters to Moody Blues |
| MCP resources & prompts interception | **NOT SUPPORTED** | Pass through unrecorded/unfaulted; replay exposes tools only |
