# Forward roadmap (Sprints 26–30)

_Proposed engineering roadmap recorded in Sprint 25 (2026-12-28). Treats the five-sprint plan as a
proposal and explicitly documents architecture-audit adjustments rather than silently expanding
scope._

## Proposed sprints

### Sprint 26 — Composable Fault Engine & Procedural Generation

**Core goal:** Strengthen existing fault mechanisms, enable reproducible scenario combinations, and
improve verification accuracy.

- **Proposed scope:**
  1. **World fault generalization (TD-07):** Replace the closed `FaultSpec.operation` literal with
     world-declared write/read operation descriptors so new worlds plug into `GatewayCore` without
     editing core contracts, while preserving CRM golden compatibility (`crm_e44393a.json`) and
     `WORLD_TIERS` hashes.
  2. **World-side `ComposableScenarioSpec` executor:** Adapt `ExperimentCoordinator` and
     `world_runner` to execute `world`-targeted `ComposableScenarioSpec` instances (including
     parameterized initial conditions and `spec_sha256` provenance in run evidence).
  3. **Deterministic procedural scenario generator:** Generate seeded suites of
     `ComposableScenarioSpec` instances varying timing (`trigger_on_call` / `occurrence`), failure
     sequences, and compound interacting faults (e.g., `phantom_success` + `stale_read` +
     `latency_ms` + `tool_error`).
  4. **Live MCP proxy safety gate (TD-09):** Add explicit `--allow-live-faults` authorization flag
     (or opt-in env guard) when `--fault-plan` is paired with a live `--target`, keeping `--replay`
     frictionless and safe by default.
  5. **Replay & verification accuracy (TD-14):** Record upstream exceptions (timeouts/errors) in
     `ShadowCassette` and improve multi-write replay state tracking so repeated writes do not mask
     verification reads.
  6. **Packaging lockfile cleanup (TD-06):** Declare `jsonschema` and `pyyaml` explicitly in
     `pyproject.toml`, evaluate an optional `[sdk]` extra or explicit dependency on
     `moody-blues-sdk`, and refresh `uv.lock` in an online CI/dev environment.

### Sprint 27 — Universal Connectivity & Environment Discovery

**Core goal:** Enable external agents to connect through generic, documented interfaces with
minimal integration effort.

- **Proposed scope:**
  - Environment and tool discovery workflows (`proxy-init` improvements, multi-server MCP topology
    manifests, capability profile generation into `AgentCapabilityProfile`).
  - Generic framework-neutral adapter patterns (MCP stdio/Streamable HTTP onboarding guides,
    lightweight HTTP/containerized target connector without embedding any app-specific code).
  - MCP resource and prompt observation/replay support where needed (TD-14).
  - Operator-documented reverse-proxy / TLS deployment recipe for `/api/mcp-proxy/*` (TD-15).

### Sprint 28 — Dynamic Scenario Generation & Adaptive Campaigns

**Core goal:** Generate context-aware scenarios, run automated testing campaigns, and adapt
exploration based on observed weaknesses.

- **Proposed scope:**
  - Context-aware deterministic generator using `AgentCapabilityProfile` + confirmed
    `WorkflowManifest` tool graphs.
  - Automated multi-scenario campaign runner with bounded budgets, crash recovery, and lineage
    tracking (`parent_spec_sha256`).
  - Preregistered five-strategy evaluation executing the
    [future evaluation protocol](../evaluations/future-evaluation-protocol.md) on unseen agents and
    non-enumerable scenario spaces (TD-13).

### Sprint 29 — Evidence Integrity & External Interoperability

**Core goal:** Strengthen evidence attribution, public contracts, headless consumption, and
interoperability with external AI systems.

- **Proposed scope:**
  - Cryptographic signing / attestation option for evidence bundles and `ProxyEvidenceBundle`
    (TD-12), while keeping unsigned `v1` bundles readable.
  - Schema versioning & contract evolution (`moody_blues.proxy_evidence.v1` compatibility
    guarantees, additive provenance fields such as `spec_sha256` in a backward-compatible or `v2`
    contract).
  - Multi-operator token / attribution hardening and headless CI consumption ergonomics (TD-15,
    TD-20).

### Sprint 30 — Release Qualification

**Core goal:** Qualify distributed artifacts, external installations, security, performance, and
independent developer adoption.

- **Proposed scope:**
  - Clean-machine qualification matrix across macOS arm64, Ubuntu amd64/arm64, Docker Desktop,
    OrbStack, Colima, and containerized self-hosted deployment (`Dockerfile.backend`) (TD-21).
  - Hosted long-lived session containment test on Vultr VM and evaluation of stronger sandbox
    runtimes (gVisor/Kata) (TD-11).
  - Independent human developer acceptance test (TD-02) and human screen-reader accessibility
    verification (TD-21).
  - Formal PyPI / container / GitHub release execution after owner credential rotation confirmation
    (TD-01) and explicit release approval.

## Architecture-audit adjustments to the proposed roadmap

The Sprint 25 audit identified three concrete adjustments that belong in the plan explicitly rather
than as silent scope expansion:

1. **Pull TD-06 (explicit dependency declarations + `uv.lock` refresh) and TD-09 (explicit live
   MCP fault authorization guard) into Sprint 26:** Both are small, high-leverage safety/packaging
   items uncovered by the Sprint 25 audit that directly protect Sprint 26–27 procedural runs.
2. **Keep `mb-world/1` stable through Sprint 26 before adding a third distinct world in Sprint 27:**
   Adding a third non-CRUD world (e.g., payments/ledger or multi-step workflow) should follow the
   generalized `FaultSpec.operation` refactor in Sprint 26 so the contract is validated against
   genuinely diverse domains.
3. **Do not build adaptive LLM loops in Sprint 26 or 27:** Keep deterministic seeded and
   context-aware baselines first-class, and gate any promotion of the Autonomous Investigator on
   the preregistered five-strategy protocol in Sprint 28.
