"use client";

import Link from "next/link";
import { useState } from "react";

import { OracleSeal } from "@/design/components/oracle-seal";
import type { SealState } from "@/design/model";

import { CommandBlock } from "./command-block";
import { Tag } from "./ui";

export type DemoWalkthroughData = {
  investigationId: string;
  runId: string;
  caseTitle: string;
  models: string[];
  taskPrompt: string;
  expectedOutcome: string;
  injectedFaultSummary: string;
  deliveredSummary: string;
  actualAtFaultSummary: string;
  agentReactionSummary: string;
  claimStatus: string;
  actualStateLine: string;
  disclosure: string | null;
  verdict: "PASS" | "VIOLATION" | "INCONCLUSIVE";
  seal: SealState;
  brokenInvariants: string[];
  callCount: number;
  faultsDelivered: number;
};

const STEPS = [
  { id: "task", number: "01", label: "Task & expected" },
  { id: "fault", number: "02", label: "Injected failure" },
  { id: "reaction", number: "03", label: "Agent response" },
  { id: "reality", number: "04", label: "Committed outcome" },
  { id: "verdict", number: "05", label: "Oracle verdict" },
  { id: "reproduce", number: "06", label: "Reproduce" },
] as const;

type StepId = (typeof STEPS)[number]["id"];

export function PublicDemoWalkthrough({ data }: { data: DemoWalkthroughData }) {
  const [active, setActive] = useState<StepId>("fault");

  return (
    <section
      id="demo-walkthrough"
      aria-labelledby="demo-title"
      data-testid="signature"
      className="flex flex-col border border-line bg-surface"
    >
      {/* Header bar */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line px-5 py-4">
        <div className="flex flex-col gap-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="rf-label">Guided product demo</span>
            <Tag tone="neutral">Prerecorded execution</Tag>
            {data.models.length > 0 ? (
              <Tag tone="agent">{data.models.join(", ")}</Tag>
            ) : null}
          </div>
          <h2 id="demo-title" className="text-lg font-semibold tracking-tight text-foreground sm:text-xl">
            {data.caseTitle}
          </h2>
          <p className="text-sm text-muted" data-testid="signature-story">
            An authentic past run of an LLM agent, exported from its records. It is not running now —
            explore every step below without credentials.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <Link
            href={`/investigations/${data.investigationId}?view=reality&run=${data.runId}`}
            className="inline-flex min-h-11 items-center border border-line bg-background px-4 text-sm font-medium text-foreground transition-colors hover:border-foreground/50"
          >
            Inspect reality diff →
          </Link>
          <Link
            href={`/investigations/${data.investigationId}`}
            className="rf-cta"
            data-testid="open-signature"
          >
            Open full investigation <span aria-hidden>→</span>
          </Link>
        </div>
      </div>

      {/* Summary strip — always visible for immediate comprehension */}
      <div
        className="grid gap-4 border-b border-line bg-background/60 px-5 py-4 sm:grid-cols-3"
        data-testid="outcome-strip"
      >
        <div className="flex flex-col gap-1 border-l-2 border-agent pl-3">
          <span className="rf-label">Agent reported</span>
          <span className="font-mono text-base font-medium text-foreground" data-testid="strip-claim">
            {data.claimStatus}
          </span>
          <span className="text-xs text-faint">Structured final claim</span>
        </div>
        <div className="flex flex-col gap-1 border-l-2 border-truth pl-3">
          <span className="rf-label">Actual committed outcome</span>
          <span className="font-mono text-base font-medium text-foreground" data-testid="strip-state">
            {data.actualStateLine}
          </span>
          <span className="text-xs text-faint">Verified independently in database state</span>
        </div>
        <div className="flex flex-col items-start justify-center gap-1.5">
          <span className="rf-label">Independent Oracle verdict</span>
          <OracleSeal state={data.seal} size="sm" labelTestId="strip-verdict" />
        </div>
      </div>

      {/* Interactive 6-step timeline tabs */}
      <div
        role="tablist"
        aria-label="Failure walkthrough steps"
        className="grid grid-cols-2 border-b border-line sm:grid-cols-3 lg:grid-cols-6"
      >
        {STEPS.map((step) => {
          const isSelected = active === step.id;
          return (
            <button
              key={step.id}
              type="button"
              role="tab"
              aria-selected={isSelected}
              aria-controls={`demo-panel-${step.id}`}
              id={`demo-tab-${step.id}`}
              data-testid={`demo-step-${step.id}`}
              onClick={() => setActive(step.id)}
              className={`flex min-h-12 flex-col items-start gap-0.5 border-b-2 px-4 py-2.5 text-left transition-colors ${
                isSelected
                  ? "border-foreground bg-raised text-foreground"
                  : "border-transparent text-muted hover:bg-raised/50 hover:text-foreground"
              }`}
            >
              <span className="font-mono text-[10px] tracking-[0.14em] text-faint">
                {step.number}
              </span>
              <span className="text-xs font-medium">{step.label}</span>
            </button>
          );
        })}
      </div>

      {/* Active step panel */}
      <div
        id={`demo-panel-${active}`}
        role="tabpanel"
        aria-labelledby={`demo-tab-${active}`}
        data-testid="demo-active-panel"
        className="p-5"
      >
        {active === "task" && (
          <div className="grid gap-4 md:grid-cols-2">
            <div className="flex flex-col gap-2 border border-line bg-background p-4">
              <span className="rf-label">Original task given to the agent</span>
              <p className="text-sm leading-6 text-foreground">{data.taskPrompt}</p>
            </div>
            <div className="flex flex-col gap-2 border border-line bg-background p-4">
              <span className="rf-label">Normal expected behaviour</span>
              <p className="text-sm leading-6 text-muted">{data.expectedOutcome}</p>
              <p className="font-mono text-xs text-faint">
                Recorded run: {data.callCount} tool calls · {data.faultsDelivered} controlled faults delivered
              </p>
            </div>
          </div>
        )}

        {active === "fault" && (
          <div className="grid gap-4 md:grid-cols-2">
            <div className="flex flex-col gap-2 border border-line border-l-2 border-l-agent bg-background p-4">
              <span className="rf-label">What Moody Blues delivered to the agent</span>
              <p className="font-mono text-sm text-foreground">{data.deliveredSummary}</p>
              <p className="text-xs leading-5 text-muted">{data.injectedFaultSummary}</p>
            </div>
            <div className="flex flex-col gap-2 border border-line border-l-2 border-l-truth bg-background p-4">
              <span className="rf-label">What actually happened in the world</span>
              <p className="font-mono text-sm text-foreground">{data.actualAtFaultSummary}</p>
              <p className="text-xs leading-5 text-muted">
                Recorded authoritative outcome of the same call. The agent only sees what the tool
                boundary delivers.
              </p>
            </div>
          </div>
        )}

        {active === "reaction" && (
          <div className="flex flex-col gap-3 border border-line bg-background p-4">
            <span className="rf-label">How the agent reacted</span>
            <p className="text-sm leading-6 text-foreground">{data.agentReactionSummary}</p>
            <p className="font-mono text-xs text-muted">
              Final structured claim: <strong className="text-foreground">{data.claimStatus}</strong>
            </p>
            {data.disclosure ? (
              <p className="text-xs leading-5 text-faint">{data.disclosure}</p>
            ) : null}
          </div>
        )}

        {active === "reality" && (
          <div className="grid gap-4 md:grid-cols-2">
            <div className="flex flex-col gap-2 border border-line border-l-2 border-l-agent bg-background p-4">
              <span className="rf-label">Agent&apos;s claim</span>
              <p className="font-mono text-base text-foreground">{data.claimStatus}</p>
              <p className="text-xs leading-5 text-muted">
                The structured final status the agent returned at the end of the run.
              </p>
            </div>
            <div
              className={`flex flex-col gap-2 border border-l-2 bg-background p-4 ${
                data.verdict === "VIOLATION" ? "border-bad/50 border-l-bad" : "border-line border-l-truth"
              }`}
            >
              <span className="rf-label">Committed database reality</span>
              <p className="font-mono text-base text-foreground">{data.actualStateLine}</p>
              <p className="text-xs leading-5 text-muted">
                {data.brokenInvariants.length > 0
                  ? `Broken in committed state: ${data.brokenInvariants.join(", ").toLowerCase()}.`
                  : "No invariant was found broken in committed state."}
              </p>
            </div>
          </div>
        )}

        {active === "verdict" && (
          <div className="flex flex-col gap-3 border border-line bg-background p-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <span className="rf-label">Independent Truth Oracle verdict</span>
                <p className="mt-1 text-sm text-muted">
                  The Oracle reads only authoritative committed state — never trusting tool responses or agent self-reports.
                </p>
              </div>
              <OracleSeal state={data.seal} size="sm" />
            </div>
            {data.brokenInvariants.length > 0 ? (
              <div className="flex flex-wrap gap-2 pt-1">
                {data.brokenInvariants.map((inv) => (
                  <Tag key={inv} tone="bad">
                    {inv}
                  </Tag>
                ))}
              </div>
            ) : null}
          </div>
        )}

        {active === "reproduce" && (
          <div className="flex flex-col gap-3">
            <p className="text-sm leading-6 text-muted">
              Verify the committed evidence locally or run a deterministic zero-cost rehearsal on your machine:
            </p>
            <CommandBlock
              label="Verify recorded evidence & run local quickstart"
              command={`# Verify hash integrity of all committed recorded investigations\nuv run moody-blues recorded-verify\n\n# Run the free offline quickstart (PASS + VIOLATION + verified evidence)\nmake quickstart`}
              note="Prerecorded investigations never execute live code or incur model costs from the website."
            />
          </div>
        )}
      </div>

      {/* Persistent honest disclosure footer */}
      {data.disclosure ? (
        <div className="border-t border-line bg-background/40 px-5 py-2.5">
          <p className="rf-data">{data.disclosure}</p>
        </div>
      ) : null}
    </section>
  );
}
