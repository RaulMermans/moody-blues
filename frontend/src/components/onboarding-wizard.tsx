"use client";

import Link from "next/link";
import { useState } from "react";

import { CommandBlock } from "./command-block";
import { Tag } from "./ui";

type MethodId = "python_sdk" | "mcp_proxy" | "synthetic_worlds" | "external_agents" | "offline_replay";

type IntegrationMethod = {
  id: MethodId;
  name: string;
  tagline: string;
  oracleKind: string;
  prerequisites: string[];
  observes: string[];
  capabilities: string[];
  limitations: string[];
  discoverCmd: string;
  discoverNote: string;
  configureCmd: string;
  configureNote: string;
  campaignCmd: string;
  campaignNote: string;
  reviewCmd: string;
};

const METHODS: IntegrationMethod[] = [
  {
    id: "mcp_proxy",
    name: "MCP Proxy",
    tagline: "Wrap any stdio MCP server to observe calls, inject faults, and grade protocol behaviour.",
    oracleKind: "Protocol Oracle (behavioural checks)",
    prerequisites: [
      "Python 3.12+ with moody-blues installed",
      "An existing stdio MCP server and any MCP-compatible agent/client (Python, Node.js/TypeScript, PydanticAI)",
      "Owner-confirmed tool manifest (required before injecting phantom faults)",
    ],
    observes: [
      "Every MCP tool listing and tool invocation passing through the proxy",
      "Both what the upstream server actually returned and what the client was told after fault injection",
      "Canary tool calls (blocked before reaching upstream) and retry/recovery patterns",
    ],
    capabilities: [
      "Deterministic fault plans compiled from an owner-confirmed manifest",
      "Zero-cost offline cassette recording (0600 owner-only) and replay",
      "Redacted ProxyEvidenceBundle export and optional capability-negotiated delivery",
    ],
    limitations: [
      "Protocol Oracle grades observed protocol behaviour — it does NOT verify private upstream database state",
      "Resources and prompts pass through unrecorded and unfaulted",
      "Tool manifests must be explicitly confirmed by the tool owner; Moody Blues never infers mutability from tool names",
    ],
    discoverCmd: `# Inspect an MCP server and draft a read-only capability descriptor + tool manifest
uv run moody-blues discover --mcp-cmd "python examples/mcp-proxy/mock_server.py" --out descriptor.json
uv run moody-blues proxy-init --upstream "python examples/mcp-proxy/mock_server.py" --out manifest.json`,
    discoverNote: "Read-only discovery lists tool schemas without executing mutating calls.",
    configureCmd: `# After reviewing and setting "confirmed": true on each tool you own in manifest.json:
uv run moody-blues proxy-compile --manifest manifest.json --out fault-plan.json

# Verify the proxy with a scripted client or your own MCP agent:
uv run moody-blues proxy --upstream "python examples/mcp-proxy/mock_server.py" --plan fault-plan.json --ledger ledger.jsonl`,
    configureNote: "Stdout carries the MCP JSON-RPC protocol; all proxy diagnostics write to stderr.",
    campaignCmd: `# Generate and run an adaptive testing campaign against your MCP target
uv run moody-blues campaign-init --name mcp-reliability-check --descriptor descriptor.json --strategy trace_aware --max-scenarios 8 --seed 42 --out ./campaigns/mcp-check
uv run moody-blues campaign-run --campaign-dir ./campaigns/mcp-check --mcp-cmd "python examples/mcp-proxy/mock_server.py"`,
    campaignNote: "Scenarios are dynamically generated from the discovered capability descriptor.",
    reviewCmd: `uv run moody-blues proxy-verify --ledger ledger.jsonl
uv run moody-blues campaign-report --campaign-dir ./campaigns/mcp-check`,
  },
  {
    id: "python_sdk",
    name: "Python SDK",
    tagline: "Connect a Python agent over the standard-library mb-agent/1 protocol inside a sandbox.",
    oracleKind: "Truth Oracle (independent state verification)",
    prerequisites: [
      "Python 3.12+ and moody-blues-sdk (standard library only; zero backend imports)",
      "Docker available for isolated sandbox execution (no host mounts, networking disabled)",
    ],
    observes: [
      "Structured mb-agent/1 tool proposals, arguments, and final completion claims",
      "Actual committed SQLite world state read independently by the Truth Oracle after the agent stops",
      "Exact divergence between delivered fault responses and committed records",
    ],
    capabilities: [
      "Full Truth Oracle verification across CRM, Job Queue, and Inventory worlds",
      "Strict host-enforced allowlists, quotas, deadlines, and single-execution guarantees",
      "Optional host-brokered model calls (Ollama local or budget-capped Vultr) without exposing keys to the agent",
    ],
    limitations: [
      "Runs strictly inside the isolated sandbox; uncontained execution is not supported",
      "Malformed protocol lines terminate the run immediately (never repaired)",
      "External agents never choose models or endpoints; only host-allowlisted models can be lent",
    ],
    discoverCmd: `# Export the capability descriptor for a target world (crm, jobqueue, or inventory)
uv run moody-blues descriptor-init --world crm --out crm-descriptor.json
uv run moody-blues descriptor-validate crm-descriptor.json`,
    discoverNote: "See examples/external-agent/, examples/job-queue-agent/, and examples/inventory-agent/ for minimal SDK templates.",
    configureCmd: `# Preflight-check your external agent bundle and manifest before running
uv run moody-blues external-preflight examples/external-agent`,
    configureNote: "Preflight verifies manifest schema, world scopes, and digest-pinned sandbox image availability.",
    campaignCmd: `# Run a single controlled failure test against your SDK agent
uv run moody-blues external-run examples/external-agent --world crm

# Or run the full offline demo across worlds
uv run moody-blues external-demo`,
    campaignNote: "Live model inference is opt-in and requires explicit --confirm-billable and spend caps.",
    reviewCmd: `uv run moody-blues recorded-verify
uv run moody-blues evidence-audit`,
  },
  {
    id: "synthetic_worlds",
    name: "Synthetic Worlds",
    tagline: "Test recovery policies against built-in deterministic SQLite worlds with a Truth Oracle.",
    oracleKind: "Truth Oracle (independent SQLite state)",
    prerequisites: [
      "Python 3.12+ with moody-blues installed (no Docker or API keys needed for offline world demos)",
    ],
    observes: [
      "Every read/write tool call through the deterministic fault-injection gateway",
      "Authoritative SQLite rows before and after execution, including duplicate side effects and stock conservation",
      "Every invariant evaluated and every discrepancy between tool response and committed state",
    ],
    capabilities: [
      "Three built-in worlds: CRM (customers), Job Queue (async jobs), Inventory (finite stock reservations)",
      "Procedural, coverage-guided, and trace-aware adaptive campaign generation",
      "Automatic failure reproduction, causal attribution, and bounded scenario minimization",
    ],
    limitations: [
      "Reference executors are deterministic scripts — never describe their output as LLM behaviour",
      "Built-in worlds are trusted backend plugins; custom worlds must be registered in code, not uploaded via HTTP",
    ],
    discoverCmd: `# Run the built-in zero-cost quickstart (real PASS + real VIOLATION + verified evidence)
make quickstart

# Inspect world capabilities as a standard descriptor
uv run moody-blues descriptor-init --world inventory --out inventory-descriptor.json`,
    discoverNote: "All synthetic worlds run 100% offline with deterministic SQLite files.",
    configureCmd: `# Initialize a seeded adaptive campaign against the Inventory world
uv run moody-blues campaign-init \\
  --name inventory-fault-check \\
  --descriptor inventory-descriptor.json \\
  --strategy trace_aware \\
  --fault phantom_failure \\
  --max-scenarios 6 \\
  --seed 3101 \\
  --out ./campaigns/inventory-check`,
    configureNote: "Use --strategy trace_aware (recommended deterministic default) or coverage_guided.",
    campaignCmd: `# Execute the campaign, minimize discovered failures, and sign the evidence bundle
uv run moody-blues campaign-run --campaign-dir ./campaigns/inventory-check --executor inv_blind_retry
uv run moody-blues evidence-keygen --producer-id local-ci --out ./keys
uv run moody-blues campaign-sign --campaign-dir ./campaigns/inventory-check --private-key ./keys/local-ci.pem`,
    campaignNote: "Pre-reserved budgets and transactional crash recovery protect every campaign run.",
    reviewCmd: `uv run moody-blues campaign-verify --target ./campaigns/inventory-check/manifest.json --keyring ./keys/trusted-keyring.json
uv run moody-blues campaign-report --campaign-dir ./campaigns/inventory-check`,
  },
  {
    id: "external_agents",
    name: "External Agents (Local / Live LLM)",
    tagline: "Evaluate an external agent backed by local Ollama or budget-capped Vultr inference.",
    oracleKind: "Truth Oracle + Host Model Broker",
    prerequisites: [
      "Docker installed with digest-pinned sandbox image pulled",
      "For local LLM testing: Ollama running on loopback (127.0.0.1:11434) with an allowlisted model",
      "For paid inference: server-side Vultr inference key configured + explicit --confirm-billable and --approved-spend-usd",
    ],
    observes: [
      "All brokered model calls (recorded by hash and size; conversation content is never stored raw)",
      "Tool invocations, injected faults, and independent Truth Oracle verdicts",
      "Clear evidence provenance separating local_ollama, live_provider, and external_scripted runs",
    ],
    capabilities: [
      "Zero network access inside the agent container — model calls proxy strictly through the host broker",
      "No automatic retries on uncertain model calls; spend ledger tracks every reservation",
      "Prompt-fit checks prevent silent context truncation on local Ollama models",
    ],
    limitations: [
      "Local Ollama and paid Vultr inference are never mixed in a single run",
      "Reserved evaluation worlds are refused for ad-hoc external runs",
      "Model-assisted Investigator remains EXPERIMENTAL; deterministic trace_aware campaigns are recommended",
    ],
    discoverCmd: `# Verify local Ollama connectivity and sandbox readiness (non-chargeable)
uv run moody-blues doctor
uv run moody-blues local-preflight`,
    discoverNote: "Local runs never touch the paid spend ledger and are bounded by LOCAL_POLICY.",
    configureCmd: `# Preflight your external agent bundle
uv run moody-blues external-preflight examples/external-agent`,
    configureNote: "Credentials remain strictly server-side and are never injected into the sandbox environment.",
    campaignCmd: `# Run an external agent investigation using local Ollama (zero provider spend)
uv run moody-blues external-investigate examples/external-agent --world crm --local-model qwen2.5:7b`,
    campaignNote: "For paid inference, add --confirm-billable and --approved-spend-usd explicitly.",
    reviewCmd: `uv run moody-blues evidence-audit
uv run moody-blues live-budget`,
  },
  {
    id: "offline_replay",
    name: "Recorded & Offline Replay",
    tagline: "Replay recorded MCP cassettes and verify exported evidence bundles completely offline.",
    oracleKind: "Protocol Oracle (simulated upstream) + Offline Verifier",
    prerequisites: [
      "Python 3.12+ with moody-blues installed",
      "A recorded cassette (0600 owner-only) or exported campaign/investigation bundle",
    ],
    observes: [
      "Deterministic replay of recorded upstream answers and exceptions without opening any network connection",
      "Argument schema validation before lookup and explicit replay provenance on every call",
      "Offline SHA-256 hash checks, mb-jcs-v2 canonical serialization, and Ed25519 signature verification",
    ],
    capabilities: [
      "Re-run fault injection experiments deterministically in CI without external APIs or flakiness",
      "Verify signed and unsigned campaign bundles offline with campaign-verify",
      "Export redacted ProxyEvidenceBundle / CampaignEvidenceExport artifacts safely",
    ],
    limitations: [
      "Raw cassettes contain unredacted payloads and are refused by export, push, and HTTP APIs",
      "A replay marks upstream_executed as simulated; never equate replay passes with live production health",
      "A valid Ed25519 signature proves integrity and producer attribution, NOT that assertions are true",
    ],
    discoverCmd: `# Verify all committed recorded investigations in this repository
uv run moody-blues recorded-verify`,
    discoverNote: "Every committed recorded investigation is hash-pinned against evidence/recorded/manifest.json.",
    configureCmd: `# Record an owner-only cassette once, then replay offline with a compiled fault plan
uv run moody-blues proxy --upstream "python examples/mcp-proxy/mock_server.py" --record ./local.cassette.json --ledger record.jsonl
uv run moody-blues proxy --replay ./local.cassette.json --plan fault-plan.json --ledger replay.jsonl`,
    configureNote: "Never commit *.cassette.json files; Moody Blues enforces 0600 permissions and blocks cassette egress.",
    campaignCmd: `# Verify a signed public demo campaign bundle offline
uv run moody-blues campaign-verify --target evidence/recorded/campaigns/cmp_5588f27ef0e27527/manifest.json \\
  --keyring evidence/recorded/campaigns/trusted-keyring.json`,
    campaignNote: "Exit code 0 confirms hash integrity, accounting consistency, and Ed25519 signature validity.",
    reviewCmd: `uv run moody-blues proxy-verify --ledger replay.jsonl
uv run moody-blues contracts-export --out-dir ./docs/contracts`,
  },
];

export function OnboardingWizard() {
  const [selectedId, setSelectedId] = useState<MethodId>("mcp_proxy");
  const method = METHODS.find((m) => m.id === selectedId) ?? METHODS[0];

  return (
    <div className="flex flex-col gap-10" data-testid="onboarding-wizard">
      {/* Step 1: Select connection method */}
      <section aria-labelledby="step-1-title" className="flex flex-col gap-4">
        <div className="flex items-baseline gap-3">
          <span className="font-mono text-xs text-faint">STEP 01</span>
          <h2 id="step-1-title" className="rf-section-title">
            Select your connection method
          </h2>
        </div>
        <div
          role="radiogroup"
          aria-label="Integration methods"
          className="grid gap-3 sm:grid-cols-2 lg:grid-cols-5"
        >
          {METHODS.map((m) => {
            const active = m.id === selectedId;
            return (
              <button
                key={m.id}
                type="button"
                role="radio"
                aria-checked={active}
                data-testid={`method-${m.id}`}
                onClick={() => setSelectedId(m.id)}
                className={`flex min-h-24 flex-col justify-between gap-2 border p-4 text-left transition-colors ${
                  active
                    ? "border-foreground bg-raised text-foreground"
                    : "border-line bg-surface text-muted hover:border-foreground/40 hover:text-foreground"
                }`}
              >
                <span className="text-sm font-semibold">{m.name}</span>
                <span className="text-xs leading-5 text-muted">{m.tagline}</span>
              </button>
            );
          })}
        </div>
      </section>

      {/* Step 2: What Moody Blues observes */}
      <section
        aria-labelledby="step-2-title"
        className="grid gap-6 border border-line bg-surface p-6 lg:grid-cols-2"
        data-testid="onboarding-method-detail"
      >
        <div className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-mono text-xs text-faint">STEP 02</span>
            <Tag tone="truth">{method.oracleKind}</Tag>
          </div>
          <h2 id="step-2-title" className="text-lg font-semibold text-foreground">
            What Moody Blues observes ({method.name})
          </h2>
          <ul className="flex list-disc flex-col gap-2 pl-5 text-sm leading-6 text-muted">
            {method.observes.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </div>

        <div className="flex flex-col gap-4 border-t border-line pt-4 lg:border-l lg:border-t-0 lg:pl-6 lg:pt-0">
          <div>
            <h3 className="rf-label">Prerequisites</h3>
            <ul className="mt-2 flex list-disc flex-col gap-1.5 pl-5 text-xs leading-5 text-muted">
              {method.prerequisites.map((p) => (
                <li key={p}>{p}</li>
              ))}
            </ul>
          </div>
          <div>
            <h3 className="rf-label">Supported capabilities</h3>
            <ul className="mt-2 flex list-disc flex-col gap-1.5 pl-5 text-xs leading-5 text-muted">
              {method.capabilities.map((c) => (
                <li key={c}>{c}</li>
              ))}
            </ul>
          </div>
          <div>
            <h3 className="rf-label text-warn">Explicit limitations</h3>
            <ul className="mt-2 flex list-disc flex-col gap-1.5 pl-5 text-xs leading-5 text-faint">
              {method.limitations.map((l) => (
                <li key={l}>{l}</li>
              ))}
            </ul>
          </div>
        </div>
      </section>

      {/* Step 3: Discover tools & operations */}
      <section aria-labelledby="step-3-title" className="flex flex-col gap-3">
        <div className="flex items-baseline gap-3">
          <span className="font-mono text-xs text-faint">STEP 03</span>
          <h2 id="step-3-title" className="rf-section-title">
            Discover supported tools &amp; operations
          </h2>
        </div>
        <CommandBlock
          label={`Discovery · ${method.name}`}
          command={method.discoverCmd}
          note={method.discoverNote}
          testId="onboarding-discover-cmd"
        />
      </section>

      {/* Step 4: Configure authorized testing environment */}
      <section aria-labelledby="step-4-title" className="flex flex-col gap-3">
        <div className="flex items-baseline gap-3">
          <span className="font-mono text-xs text-faint">STEP 04</span>
          <h2 id="step-4-title" className="rf-section-title">
            Configure the authorized testing environment
          </h2>
        </div>
        <CommandBlock
          label={`Configuration · ${method.name}`}
          command={method.configureCmd}
          note={method.configureNote}
          testId="onboarding-configure-cmd"
        />
      </section>

      {/* Step 5: Generate first testing campaign */}
      <section aria-labelledby="step-5-title" className="flex flex-col gap-3">
        <div className="flex items-baseline gap-3">
          <span className="font-mono text-xs text-faint">STEP 05</span>
          <h2 id="step-5-title" className="rf-section-title">
            Generate &amp; run your first testing campaign
          </h2>
        </div>
        <CommandBlock
          label={`Run campaign · ${method.name}`}
          command={method.campaignCmd}
          note={method.campaignNote}
          testId="onboarding-campaign-cmd"
        />
        <p className="text-xs text-muted">
          Want to customize fault types, seeds, budgets, or concurrency interactively?{" "}
          <Link href="/campaigns?tab=configure" className="rf-link">
            Open the Campaign Configurator →
          </Link>
        </p>
      </section>

      {/* Step 6: Review & verify results */}
      <section aria-labelledby="step-6-title" className="flex flex-col gap-3">
        <div className="flex items-baseline gap-3">
          <span className="font-mono text-xs text-faint">STEP 06</span>
          <h2 id="step-6-title" className="rf-section-title">
            Review &amp; verify results
          </h2>
        </div>
        <CommandBlock
          label={`Verify & report · ${method.name}`}
          command={method.reviewCmd}
          testId="onboarding-review-cmd"
        />
        <div className="flex flex-wrap items-center gap-3 pt-1">
          <Link href="/campaigns" className="rf-cta rf-cta-quiet">
            Inspect campaign dashboard <span aria-hidden>→</span>
          </Link>
          <Link href="/evidence" className="inline-flex min-h-11 items-center px-3 text-sm text-muted hover:text-foreground">
            Learn how verification works
          </Link>
        </div>
      </section>
    </div>
  );
}
