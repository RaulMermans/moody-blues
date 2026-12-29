# Adaptive Testing Campaigns Architecture

This document describes the Sprint 28 adaptive testing campaign layer (`backend/moody_blues/campaigns/` and `backend/moody_blues/contracts/campaigns.py`).

## Architectural Boundaries

Campaign orchestration sits **above** the existing trusted execution and verification layers without replacing or duplicating them:

```
EnvironmentCapabilityDescriptor + CampaignSpec (declarative, no paths/commands)
                       │
                       ▼
           CampaignRunner (trusted coordinator)
           ├── Strategy & Adaptive Selector (adaptive.py)
           │     ├── CampaignKnowledgeState (campaign-scoped, isolated)
           │     ├── Optional ProposalModelPort (untrusted JSON -> 7-gate validator)
           │     └── SelectionDecision + SelectionScoreBreakdown (audit trail)
           ├── Atomic Checkpoint Store (state.json, inflight.json, runs/*.json)
           ├── Bounded Attribution & Minimization (investigation.py)
           └── Existing Execution & Verification Engines (unchanged)
                 ├── World Engine + TruthOracle (world_reference / world_external_agent)
                 └── MCP Proxy + ShadowReplay + ProtocolOracle (mcp_replay / mcp_live_authorized)
```

## Contracts

| Schema | Purpose |
|---|---|
| `moody_blues.campaign_spec.v1` | Declarative campaign specification: target identity, `EnvironmentCapabilityDescriptor`, allowed faults, strategy, seed, hard `CampaignBudget`, `StoppingConditions`, `ReproductionPolicy`. Contains zero executable paths or credentials. |
| `moody_blues.campaign_state.v1` | Checkpointed lifecycle state (`created`, `validated`, `running`, `paused`, `completed`, `cancelled`, `budget_exhausted`, `failed`, `interrupted`), per-run records, `CampaignKnowledgeState`, attribution reports, and minimization reports. |
| `moody_blues.campaign_report.v1` | Transparent campaign summary separating planned/executed/valid/invalid/interrupted runs, scheduled vs delivered faults, operation/fault/delivered/verification coverage, PASS/VIOLATION/INCONCLUSIVE counts, unique fault-induced vs baseline failures, reproduction rate, minimized cases, unexplored conditions, and uncertainty notes. |
| `moody_blues.campaign_export.v1` | Portable, recursively redacted evidence bundle (`contains_unredacted_payloads: false`, zero raw cassettes) with spec SHA-256 integrity binding. |

## Lifecycle & Crash Recovery

1. `campaign-init` writes `state.json` in `created` state.
2. `campaign-run` validates both the declarative spec and the operator-supplied runtime bindings (`OperatorExecutionBindings`), transitions to `validated` → `running`, and persists `inflight.json` immediately before each scenario execution.
3. After each scenario finishes, `inflight.json` is removed, per-run evidence is written to `runs/<run_id>.json`, `CampaignKnowledgeState` is updated from trusted Oracle/proxy records only, and `state.json` is atomically replaced (`os.replace`).
4. If the process crashes mid-run, `recover_campaign` (also invoked automatically on `campaign-resume`) converts the leftover `inflight.json` entry into an explicit `status="interrupted"` run record **without silently re-executing** the unfinished operation.

## Deterministic Adaptive Selection

In `adaptive_deterministic` mode, after each persisted run:
1. Trusted tool traces, fault delivery outcomes, recoveries, and verified `FailureSignature` entries update `CampaignKnowledgeState`.
2. `generate_candidate_pool` generates coverage-directed candidates informed by runtime-observed traces plus targeted follow-up mutations (initial-state variations and fault perturbations) around newly discovered verified failures.
3. `score_candidate` ranks every non-duplicate candidate transparently across 8 inspectable factors: `novelty`, `delivery_likelihood`, `unexplored_coverage`, `failure_followup`, `severity_weight`, `reproduction_confidence`, `cost_efficiency`, and `redundancy_penalty`.
4. Undelivered fault triggers are recorded in `undelivered_fault_triggers` and penalized (`delivery_likelihood = 0.1`) on subsequent steps so budget is focused on triggers that actually fire.

## Failure Attribution & Scenario Minimization

- **Attribution (`investigate_failure`):** For newly discovered verified failures (outside live endpoints), runs up to four controlled contrasts:
  1. Fresh exact reproduction
  2. Clean control (0 faults) to distinguish `agent_defect` from `fault_induced`
  3. Single-fault ablations when multiple faults were scheduled (detects `combination_required`)
  4. First-fault timing shift (`call 1` ↔ `call 2`)
  Every report includes an explicit causality note stating that controlled contrasts within this environment do not establish general causality.
- **Minimization (`minimize_failure`):** Greedily attempts bounded reductions—removing all faults, dropping individual faults, reducing `span` to 1, removing `trigger_condition`, and zeroing `initial_records_count`—keeping only reductions that preserve the exact verified failure under the **unchanged** Oracle and invariants. Original evidence is never overwritten.

## Headless Developer CLI Workflow

```bash
# 1. Discover capabilities and build an environment descriptor (or use --world shortcut)
uv run moody-blues descriptor-init --world inventory --out /tmp/inv-desc.json

# 2. Initialize a declarative adaptive campaign
uv run moody-blues campaign-init \
  --descriptor /tmp/inv-desc.json \
  --dir /tmp/cmp-inv \
  --name inv-adaptive-01 \
  --target-id inv_blind_retry \
  --target-kind world_reference \
  --strategy adaptive_deterministic \
  --max-scenarios 8 --max-tool-calls 120

# 3. Execute with explicit operator bindings (supports --pause-after N)
uv run moody-blues campaign-run --dir /tmp/cmp-inv --executor inv_blind_retry

# 4. Inspect status & failure signatures
uv run moody-blues campaign-status --dir /tmp/cmp-inv

# 5. Resume if paused or interrupted
uv run moody-blues campaign-resume --dir /tmp/cmp-inv --executor inv_blind_retry

# 6. Minimize a discovered failure signature
uv run moody-blues campaign-minimize \
  --dir /tmp/cmp-inv --signature fsig_<id> --executor inv_blind_retry --out /tmp/min-spec.json

# 7. Export portable redacted campaign evidence
uv run moody-blues campaign-report --dir /tmp/cmp-inv --export-out /tmp/campaign-export.json
```

For external `mb-agent/1` agents, pass `--target-kind world_external_agent` on `campaign-init` and `--agent path/to/agent.toml` on `campaign-run` (runs exclusively inside the pinned Docker sandbox). For external MCP consumers on offline replay cassettes, pass `--target-kind mcp_replay` and supply `--manifest`, `--cassette`, and `--agent-cmd` explicitly.
