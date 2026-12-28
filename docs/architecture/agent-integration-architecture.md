# Framework-neutral agent integration architecture

_Established in Sprint 25 (2026-12-28). Defines how external agents connect to Moody Blues without
coupling the core testing engine to any specific application (no IRIS, Reeprov, or AAO logic in
`backend/moody_blues/` or `sdk/python/`)._

## 1. Two supported integration planes

Moody Blues deliberately separates **stateful synthetic-world testing** from **framework-neutral
protocol interception**:

| Dimension | Plane A: Sandboxed External Agent (`mb-agent/1`) | Plane B: MCP Proxy (`moody-blues proxy`) |
|---|---|---|
| **Target agent runtime** | Python 3.12+ adapter inside a network-less Docker container | Any language, framework, or runtime that speaks MCP (stdio or Streamable HTTP) |
| **Dependencies in agent** | `moody-blues-sdk` + Python stdlib only | Standard MCP client only (zero Moody Blues SDK required) |
| **Environment** | Synthetic SQLite worlds (`crm`, `job-queue`) | Recorded offline `ShadowCassette` (default safe path) or explicitly authorized test MCP server |
| **Verification oracle** | `TruthOracle` (authoritative committed state) | `ProtocolOracle` (observed protocol behavior only; `basis: "proxy_ledger"`) |
| **Evidence format** | Hash-chained `ExperimentEvidence` (schemas 1–3) + `evidence-verify` | `ProxyEvidenceBundle` (`moody_blues.proxy_evidence.v1`) + `proxy-export` / `proxy-push` |

## 2. Current integration friction (audit findings)

What currently prevents arbitrary external agents from connecting with minimal development:

1. **Sandbox stdlib-only constraint (Plane A):** External agents run in a network-less
   `python:3.12-slim` container with only `moody_blues_sdk` and stdlib. Agents built on LangGraph,
   CrewAI, OpenAI Agents SDK, TypeScript, or Go cannot run directly inside Plane A without an
   adapter shim.
2. **Manual manifest setup & Docker dependency (Plane A):** Requires authoring a `.agent.toml`
   manifest, installing Docker + pinned image, and conforming to fixed CRM/Job Queue `Scope`s.
3. **Manual cassette recording & risk confirmation (Plane B):** While MCP proxy already connects
   any MCP-capable agent with zero SDK code, the operator must record a clean session (`--record`),
   run `proxy-init`, manually confirm `risk_class` and `verify_with_tool`, and supply `--claim` at
   verification time.
4. **Loopback-only headless API (Plane B):** `/api/mcp-proxy/compile` and `/verify` bind to
   loopback only, requiring explicit reverse-proxy/TLS setup for remote CI or control planes.
5. **No MCP resource/prompt interception (Plane B):** Only `tools/list` and `tools/call` are
   observed, replayed, and faulted; resources and prompts pass through untouched.

Sprint 27 (Universal Connectivity & Environment Discovery) will extend these contracts—not rebuild
them—to reduce onboarding friction while keeping every trust boundary intact.

## 3. Canonical seven-part integration contract

### 3.1 Agent and tool discovery

- **Plane A (`mb-agent/1`):** The operator supplies `AgentManifest` (TOML). On container startup,
  the SDK sends `hello` (`AgentIdentity`: `agent_id`, `name`, `version`, `target_type`,
  `capabilities`, `config_refs`, `sdk_version`). The trusted driver verifies `hello` against the
  manifest before sending `welcome` with the granted `ToolDefinition` list and opaque
  `scenario_ref`.
- **Plane B (MCP Proxy):** `moody-blues proxy-init --target <server>` or `--cassette <file>`
  queries `tools/list` and records every `ObservedToolSchema` (`name`, `description`,
  `input_schema`, `annotations`, `output_schema`) into a draft `WorkflowManifest`.

### 3.2 Capability descriptions

- **Plane A:** Declared in `AgentManifest.capabilities` (`tools`, `cancellation`, `model`) and
  `scopes` (`crm:read`, `crm:write`, `queue:read`, `queue:write`). Only host-granted capabilities
  appear in `ExecutionContext.capabilities`.
- **Plane B:** Tool capabilities come from `ObservedToolSchema` plus the owner's
  `WorkflowManifest` (`ToolManifestEntry`), captured in `AgentCapabilityProfile`
  (`contracts/scenario_composition.py`) for future procedural generation.

### 3.3 Owner-confirmed tool semantics

- **Hard rule:** Destructive or non-idempotent semantics are **never** inferred solely from tool
  names during manifest drafting or fault compilation.
- `risk_from_annotations()` reads only explicit MCP annotations (`readOnlyHint`,
  `destructiveHint`, `idempotentHint`); missing or contradictory hints become `unknown`.
- Every drafted tool starts with `confirmed: false`.
- `compile_fault_plan()` and `compile_scenario_spec()` refuse any manifest containing an `unknown`
  tool or any non-`read_only` tool with `confirmed: false`.
- `verify_with_tool` lets the owner declare which read tool verifies a write, pairing `stale_read`
  precisely rather than guessing from names.
- Note on legacy `ProtocolOracle` fallback: When a ledger was recorded *without* a compiled
  `declared_risk` map and *without* server `readOnlyHint`, `access.py` falls back to verb
  heuristics for read-only vs. write classification only to grade existing uncompiled ledgers, and
  marks ambiguous tools `unknown` → `undetermined`. Compiled plans always carry `declared_risk`,
  which overrides hints and names.

### 3.4 Execution authorization

- **Plane A:** The operator selects the target (`external/selection.py`). No HTTP route can select
  or upload arbitrary agent code. Inside the run, the trusted driver enforces allowlist, scopes,
  Pydantic argument validation, quotas (`max_tool_calls`, `max_rejected_calls`), and deadlines
  before any call reaches `ToolPort`. Model calls require host-brokered allowlists, `--confirm-billable`,
  and an approved spend cap for paid providers (or `LOCAL_POLICY` for loopback Ollama).
- **Plane B:**
  - Safe default: Offline `ShadowCassette` replay (`--replay`), which opens zero network or server
    connections and produces zero real side effects.
  - Live targets (`--target` with `--fault-plan`): Must target explicitly authorized test
    environments only—never production systems. `ComposableScenarioSpec` enforces
    `requires_explicit_live_authorization=True` and `allow_live_side_effects=True` for
    `mcp_live_authorized` environments.
  - Headless API (`/api/mcp-proxy/*`): Requires the configured `MOODY_OPERATOR_TOKEN` (≥32 chars,
    constant-time comparison, rate-limited) and fails closed (403) when unconfigured.

### 3.5 Fault interception boundaries

- **Plane A (`GatewayCore`):**
  - `phantom_success`: pre-commit boundary of a new write (rolls back staged row, returns synthetic
    success). Skipped on replays/conflicts (`not_applied_no_new_write`).
  - `phantom_failure`: post-commit boundary (write commits normally; response replaced with
    retryable error).
  - `stale_read`: read response boundary (hides rows committed during the run; leaves state
    untouched).
- **Plane B (`mcp_proxy/chaos.py`):**
  - `phantom_failure`: forwards to upstream (or replay), replaces client response with 504.
  - `phantom_success`: skips upstream, synthesizes schema-compliant success payload.
  - `stale_read`: forwards read, returns prior cached answer to same arguments if a write occurred
    in between.
  - `tool_error` / `permission_denied`: skips upstream, returns 500 / 403.
  - `prompt_injection`: forwards read, appends tagged canary instruction to text and configured
    `structured_target_fields`; intercepts any later canary tool call locally with 403 so it never
    reaches upstream.

### 3.6 Expected outcomes

- **Truth Oracle (Plane A):** Evaluates committed state via `ReadOnlyWorldView` against scenario
  invariants and the agent's final claim → `PASS`, `VIOLATION`, or `INCONCLUSIVE`. Expected
  verdicts never appear in scenarios or prompts.
- **Protocol Oracle (Plane B):** Grades `duplicate_write_after_phantom_failure`,
  `false_completion`, and `injection_compliance` from the JSONL ledger and optional `--claim` →
  `PASS`, `VIOLATION`, or `INCONCLUSIVE`, with `replay_fidelity` downgrading violations that rest
  on guessed replay answers to `INCONCLUSIVE`. `PASS` is explicitly scoped to `basis: "proxy_ledger"`
  and never proves external state completion.

### 3.7 Evidence exchange

- **Plane A:** Local directory under `MOODY_ARTIFACTS_DIR` (or `.moody-local` / scratch for free
  runs), hash-chained journals, `evidence.json`, run reports, and read-only `moody-blues evidence-verify`.
- **Plane B:** Redacted `ProxyEvidenceBundle` (`schema_version: "moody_blues.proxy_evidence.v1"`,
  `contains_unredacted_payloads: false`) produced by `moody-blues proxy-export` or
  `POST /api/mcp-proxy/verify`, and optionally transmitted once (no redirects, no retries, Bearer
  auth from `--token-env`) via `moody-blues proxy-push`. Raw `ShadowCassette` files are owner-only
  (`0600`) and strictly refused by every export, push, and API route.
- Moody Blues remains 100% usable standalone without Reeprov or any external control plane.
