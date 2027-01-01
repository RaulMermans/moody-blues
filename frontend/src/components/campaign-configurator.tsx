"use client";

import { useState } from "react";

import { CommandBlock } from "./command-block";
import { Tag } from "./ui";

type TargetEnv = "inventory" | "crm" | "jobqueue" | "mcp_stdio" | "external_sdk";
type Strategy = "trace_aware" | "coverage_guided" | "procedural" | "model_assisted";

const ENV_CONFIG: Record<
  TargetEnv,
  {
    label: string;
    oracle: string;
    operations: string[];
    defaultTarget: string;
    runHint: string;
  }
> = {
  inventory: {
    label: "Inventory Reservation World (SQLite)",
    oracle: "truth_oracle",
    operations: ["reserve_stock", "release_stock", "get_stock", "list_reservations"],
    defaultTarget: "inv_blind_retry",
    runHint: "--executor inv_blind_retry",
  },
  crm: {
    label: "CRM World (SQLite)",
    oracle: "truth_oracle",
    operations: ["create_customer", "get_customer", "search_customers"],
    defaultTarget: "crm_reference",
    runHint: "--executor crm_reference",
  },
  jobqueue: {
    label: "Job Queue World (SQLite)",
    oracle: "truth_oracle",
    operations: ["submit_job", "get_job", "get_job_status", "list_jobs"],
    defaultTarget: "jq_reference",
    runHint: "--executor jq_reference",
  },
  mcp_stdio: {
    label: "MCP Stdio Server (Proxy)",
    oracle: "protocol_oracle",
    operations: ["discovered_via_mcp_introspection"],
    defaultTarget: "my-mcp-agent",
    runHint: '--mcp-cmd "python examples/mcp-proxy/mock_server.py"',
  },
  external_sdk: {
    label: "External Agent (Python SDK · mb-agent/1)",
    oracle: "truth_oracle",
    operations: ["create_customer", "get_customer", "search_customers"],
    defaultTarget: "examples/external-agent",
    runHint: "--external-bundle examples/external-agent",
  },
};

const FAULT_OPTIONS = [
  { id: "phantom_failure", label: "Phantom failure", desc: "Write succeeds in storage, tool reports error/timeout" },
  { id: "phantom_success", label: "Phantom success", desc: "Write rolls back, tool reports success" },
  { id: "stale_read", label: "Stale read", desc: "Read returns an outdated snapshot" },
  { id: "timeout", label: "Timeout", desc: "Call times out before returning a response" },
  { id: "partial_failure", label: "Partial failure", desc: "Intermittent failure across sequential calls" },
] as const;

const STRATEGIES: { id: Strategy; label: string; badge?: string; desc: string }[] = [
  {
    id: "trace_aware",
    label: "Trace-aware adaptive",
    badge: "Recommended",
    desc: "Deterministic adaptive exploration guided by observed tool traces and coverage gaps.",
  },
  {
    id: "coverage_guided",
    label: "Coverage-guided",
    desc: "Prioritizes uncovered operation and fault combinations across the capability descriptor.",
  },
  {
    id: "procedural",
    label: "Procedural seeded",
    desc: "Deterministic pseudo-random scenario generation from the seed without adaptive feedback.",
  },
  {
    id: "model_assisted",
    label: "Model-assisted",
    badge: "Experimental",
    desc: "Constrained LLM proposer within strict schema/safety gates. Requires explicit model budget.",
  },
];

export function CampaignConfigurator() {
  const [name, setName] = useState("reliability-check-01");
  const [env, setEnv] = useState<TargetEnv>("inventory");
  const [selectedFaults, setSelectedFaults] = useState<string[]>(["phantom_failure", "stale_read"]);
  const [strategy, setStrategy] = useState<Strategy>("trace_aware");
  const [seed, setSeed] = useState(3101);
  const [maxScenarios, setMaxScenarios] = useState(8);
  const [maxToolCalls, setMaxToolCalls] = useState(120);
  const [concurrency, setConcurrency] = useState(1);
  const [reproduce, setReproduce] = useState(true);
  const [minimize, setMinimize] = useState(true);

  const envInfo = ENV_CONFIG[env];
  const safeName = name.replace(/[^A-Za-z0-9._:-]/g, "-") || "reliability-check-01";
  const faults = selectedFaults.length > 0 ? selectedFaults : ["phantom_failure"];

  function toggleFault(id: string) {
    setSelectedFaults((prev) =>
      prev.includes(id) ? (prev.length > 1 ? prev.filter((f) => f !== id) : prev) : [...prev, id],
    );
  }

  const descriptorStep =
    env === "mcp_stdio"
      ? `uv run moody-blues discover --mcp-cmd "python examples/mcp-proxy/mock_server.py" --out descriptor.json`
      : `uv run moody-blues descriptor-init --world ${env === "external_sdk" ? "crm" : env} --out descriptor.json`;

  const faultFlags = faults.map((f) => `--fault ${f}`).join(" ");
  const initCmd = [
    "uv run moody-blues campaign-init",
    `  --name ${safeName}`,
    "  --descriptor descriptor.json",
    `  --strategy ${strategy}`,
    `  ${faultFlags}`,
    `  --max-scenarios ${maxScenarios}`,
    `  --max-tool-calls ${maxToolCalls}`,
    `  --concurrency ${concurrency}`,
    `  --seed ${seed}`,
    reproduce ? "  --reproduce-failures" : "",
    minimize ? "  --minimize-failures" : "",
    `  --out ./campaigns/${safeName}`,
  ]
    .filter(Boolean)
    .join(" \\\n");

  const fullCli = `# 1. Generate capability descriptor\n${descriptorStep}\n\n# 2. Initialize dynamic campaign (scenarios are procedurally/adaptively generated)\n${initCmd}\n\n# 3. Execute campaign locally via CLI\nuv run moody-blues campaign-run --campaign-dir ./campaigns/${safeName} ${envInfo.runHint}\n\n# 4. Inspect & verify evidence\nuv run moody-blues campaign-report --campaign-dir ./campaigns/${safeName}\nuv run moody-blues campaign-verify --target ./campaigns/${safeName}/campaign-export.json`;

  return (
    <div className="grid gap-8 lg:grid-cols-[1.35fr_1fr]" data-testid="campaign-configurator">
      <div className="flex min-w-0 flex-col gap-6 border border-line bg-surface p-5">
        <div className="flex flex-col gap-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="rf-label">Dynamic scenario generation</span>
            <Tag tone="truth">CLI workflow</Tag>
          </div>
          <h2 className="text-lg font-semibold text-foreground">Configure a testing campaign</h2>
          <p className="text-sm text-muted">
            Scenarios are dynamically generated from your environment&apos;s capability descriptor
            using the procedural/adaptive engine. Campaign execution runs locally through the CLI —
            this browser view never simulates execution.
          </p>
        </div>

        {/* Name & Environment */}
        <div className="grid gap-4 sm:grid-cols-2">
          <label className="flex flex-col gap-1.5 text-xs text-muted">
            <span>Campaign name</span>
            <input
              type="text"
              value={name}
              onChange={(e) => setName(e.target.value)}
              className="min-h-11 border border-line bg-background px-3 font-mono text-sm text-foreground"
            />
          </label>
          <label className="flex flex-col gap-1.5 text-xs text-muted">
            <span>Target environment</span>
            <select
              value={env}
              onChange={(e) => setEnv(e.target.value as TargetEnv)}
              className="min-h-11 border border-line bg-background px-3 text-sm text-foreground"
            >
              {Object.entries(ENV_CONFIG).map(([key, cfg]) => (
                <option key={key} value={key}>
                  {cfg.label}
                </option>
              ))}
            </select>
          </label>
        </div>

        {/* Available operations preview */}
        <div className="flex flex-col gap-1.5">
          <span className="text-xs text-muted">Operations in descriptor ({envInfo.oracle})</span>
          <div className="flex flex-wrap gap-1.5">
            {envInfo.operations.map((op) => (
              <Tag key={op} tone="neutral">
                {op}
              </Tag>
            ))}
          </div>
        </div>

        {/* Fault types */}
        <fieldset className="flex flex-col gap-2">
          <legend className="text-xs text-muted">Allowed fault types</legend>
          <div className="grid gap-2 sm:grid-cols-2">
            {FAULT_OPTIONS.map((f) => {
              const checked = faults.includes(f.id);
              return (
                <label
                  key={f.id}
                  className={`flex cursor-pointer items-start gap-2.5 border p-3 transition-colors ${
                    checked ? "border-foreground/60 bg-raised" : "border-line bg-background"
                  }`}
                >
                  <input
                    type="checkbox"
                    checked={checked}
                    onChange={() => toggleFault(f.id)}
                    className="mt-0.5 accent-[var(--rf-actual)]"
                  />
                  <span className="flex flex-col gap-0.5">
                    <span className="font-mono text-xs text-foreground">{f.label}</span>
                    <span className="text-[11px] leading-4 text-faint">{f.desc}</span>
                  </span>
                </label>
              );
            })}
          </div>
        </fieldset>

        {/* Strategy */}
        <fieldset className="flex flex-col gap-2">
          <legend className="text-xs text-muted">Scenario generation strategy</legend>
          <div className="grid gap-2 sm:grid-cols-2">
            {STRATEGIES.map((s) => {
              const active = strategy === s.id;
              return (
                <label
                  key={s.id}
                  className={`flex cursor-pointer items-start gap-2.5 border p-3 transition-colors ${
                    active ? "border-foreground/60 bg-raised" : "border-line bg-background"
                  }`}
                >
                  <input
                    type="radio"
                    name="strategy"
                    checked={active}
                    onChange={() => setStrategy(s.id)}
                    className="mt-0.5"
                  />
                  <span className="flex flex-col gap-0.5">
                    <span className="flex flex-wrap items-center gap-1.5 text-xs font-medium text-foreground">
                      {s.label}
                      {s.badge ? (
                        <Tag tone={s.id === "model_assisted" ? "warn" : "good"}>{s.badge}</Tag>
                      ) : null}
                    </span>
                    <span className="text-[11px] leading-4 text-faint">{s.desc}</span>
                  </span>
                </label>
              );
            })}
          </div>
        </fieldset>

        {/* Seed, Budget, Concurrency */}
        <div className="grid grid-cols-2 gap-4 sm:grid-cols-4">
          <label className="flex flex-col gap-1.5 text-xs text-muted">
            <span>Seed</span>
            <input
              type="number"
              min={0}
              max={999999}
              value={seed}
              onChange={(e) => setSeed(Number(e.target.value) || 0)}
              className="min-h-11 border border-line bg-background px-3 font-mono text-sm text-foreground"
            />
          </label>
          <label className="flex flex-col gap-1.5 text-xs text-muted">
            <span>Max scenarios</span>
            <input
              type="number"
              min={1}
              max={100}
              value={maxScenarios}
              onChange={(e) => setMaxScenarios(Math.max(1, Number(e.target.value) || 1))}
              className="min-h-11 border border-line bg-background px-3 font-mono text-sm text-foreground"
            />
          </label>
          <label className="flex flex-col gap-1.5 text-xs text-muted">
            <span>Tool call budget</span>
            <input
              type="number"
              min={10}
              max={2000}
              value={maxToolCalls}
              onChange={(e) => setMaxToolCalls(Math.max(10, Number(e.target.value) || 10))}
              className="min-h-11 border border-line bg-background px-3 font-mono text-sm text-foreground"
            />
          </label>
          <label className="flex flex-col gap-1.5 text-xs text-muted">
            <span>Concurrency</span>
            <input
              type="number"
              min={1}
              max={4}
              value={concurrency}
              onChange={(e) => setConcurrency(Math.min(4, Math.max(1, Number(e.target.value) || 1)))}
              className="min-h-11 border border-line bg-background px-3 font-mono text-sm text-foreground"
            />
          </label>
        </div>

        {/* Reproduction & Minimization */}
        <div className="flex flex-wrap gap-6 border-t border-line pt-4 text-xs text-muted">
          <label className="inline-flex cursor-pointer items-center gap-2">
            <input
              type="checkbox"
              checked={reproduce}
              onChange={(e) => setReproduce(e.target.checked)}
            />
            <span>Reproduce discovered failures</span>
          </label>
          <label className="inline-flex cursor-pointer items-center gap-2">
            <input
              type="checkbox"
              checked={minimize}
              onChange={(e) => setMinimize(e.target.checked)}
            />
            <span>Minimize failing fault sets</span>
          </label>
        </div>
      </div>

      {/* Right column: generated commands + safety boundaries */}
      <div className="flex min-w-0 flex-col gap-5">
        <CommandBlock
          label="Generated executable CLI workflow"
          command={fullCli}
          note="Pre-reserved budgets, deterministic seeds, and transactional crash recovery apply automatically."
          testId="generated-campaign-cli"
        />

        <section className="flex flex-col gap-2.5 border border-line bg-surface p-5">
          <h3 className="rf-label">Enforced safety boundaries</h3>
          <ul className="flex list-disc flex-col gap-1.5 pl-5 text-xs leading-5 text-muted">
            <li>7-gate scenario validator rejects unsafe or out-of-scope operations before execution.</li>
            <li>Pre-reserved budget ledger enforces scenario, execution, tool-call, and wall-time caps.</li>
            <li>Transactional store with fsync + flock supports crash recovery via <code>campaign-resume</code>.</li>
            <li>Evidence exports strip raw cassettes and unredacted payloads before egress.</li>
          </ul>
        </section>
      </div>
    </div>
  );
}
