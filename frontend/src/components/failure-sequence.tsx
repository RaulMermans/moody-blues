import Link from "next/link";

import { firstDivergence, targetNoun } from "@/design/model";
import { actsAfterFault, firstFault } from "@/design/outcome";
import { stateLine } from "@/design/story";
import type { RealityRun } from "@/lib/evidence-types";
import { FAULT_LABEL, humanize, inRehearsal } from "@/lib/labels";

import { CommandBlock } from "./command-block";
import { Tag, VerdictTag } from "./ui";

type Stage = {
  number: string;
  label: string;
  reality: "agent" | "actual" | "fault" | "oracle" | "neutral";
  fact: string;
  detail?: string;
  diverges?: boolean;
};

const REALITY_BORDER: Record<Stage["reality"], string> = {
  agent: "border-l-agent",
  actual: "border-l-truth",
  fault: "border-l-bad",
  oracle: "border-l-foreground",
  neutral: "border-l-line",
};

const REALITY_TAG: Record<Stage["reality"], { label: string; tone: "agent" | "truth" | "bad" | "neutral" }> = {
  agent: { label: "Agent view", tone: "agent" },
  actual: { label: "Actual state", tone: "truth" },
  fault: { label: "Injected fault", tone: "bad" },
  oracle: { label: "Independent Oracle", tone: "neutral" },
  neutral: { label: "Recorded fact", tone: "neutral" },
};

/**
 * 8-stage visual failure sequence built strictly from recorded run evidence.
 * Any stage without recorded backing data is omitted — never fabricated.
 */
export function FailureSequence({
  investigationId,
  run,
}: {
  investigationId: string;
  run: RealityRun;
}) {
  const firstCall = run.agent.tool_events[0];
  const fault = firstFault(run);
  const divergence = firstDivergence(run);
  const noun = targetNoun(run);
  const Noun = noun === "agent" ? "Agent" : "Script";
  const broken = run.actual.findings.filter((f) => f.severity === "violation");

  const stages: Stage[] = [
    {
      number: "01",
      label: `${Noun} intent`,
      reality: "neutral",
      fact:
        run.agent.mission?.text ??
        `Execute task in ${run.world?.name ?? "CRM"} world (${run.world_ref})`,
      detail: `World: ${run.world?.name ?? "CRM"} · Config: ${run.config}`,
    },
  ];

  if (firstCall) {
    stages.push({
      number: "02",
      label: "Tool invocation",
      reality: "agent",
      fact: `Call #${firstCall.call_seq}: ${firstCall.tool}`,
      detail: firstCall.arguments.text.slice(0, 180),
    });
  }

  if (divergence) {
    stages.push({
      number: "03",
      label: "Actual tool execution",
      reality: "actual",
      fact: divergence.actually,
      detail: `Authoritative outcome of call #${divergence.call_seq ?? firstCall?.call_seq ?? 1}`,
    });
  }

  if (fault) {
    stages.push({
      number: "04",
      label: "Injected fault",
      reality: "fault",
      fact: (() => {
        const label = fault.fault_injected
          ? FAULT_LABEL[fault.fault_injected] ?? humanize(fault.fault_injected)
          : "Controlled fault delivered";
        return noun === "agent" ? label : inRehearsal(label);
      })(),
      detail: `Injected at call #${fault.call_seq} (${run.faults_delivered} total fault${run.faults_delivered === 1 ? "" : "s"} delivered)`,
      diverges: true,
    });
    stages.push({
      number: "05",
      label: `Information delivered to the ${noun}`,
      reality: "agent",
      fact: fault.delivered_summary,
      detail: `What the ${noun} actually received from the tool boundary`,
      diverges: run.verdict === "VIOLATION",
    });
  }

  stages.push({
    number: "06",
    label: `${Noun} reaction`,
    reality: "agent",
    fact: `The ${noun} ${actsAfterFault(run)}.`,
    detail: run.agent.claim
      ? `Final structured claim: status=${run.agent.claim.status}`
      : `Ended with ${humanize(run.agent.termination).toLowerCase()} (no valid claim)`,
  });

  stages.push({
    number: "07",
    label: "Actual committed state",
    reality: "actual",
    fact: stateLine(run),
    detail: run.actual.objective_satisfied
      ? "Objective satisfied in authoritative state"
      : "Objective NOT satisfied in authoritative state",
    diverges: run.verdict === "VIOLATION",
  });

  stages.push({
    number: "08",
    label: "Oracle verdict",
    reality: "oracle",
    fact:
      run.verdict === "VIOLATION"
        ? `VIOLATION — ${broken.map((f) => humanize(f.code)).join(", ")}`
        : run.verdict === "PASS"
          ? `PASS — ${run.actual.invariants_evaluated.length} invariants checked, none broken`
          : "INCONCLUSIVE — recorded evidence does not settle this run as a pass",
    detail: "Verified independently from committed storage; agent claims are never trusted at face value.",
  });

  return (
    <section
      aria-labelledby="failure-sequence-title"
      data-testid="failure-sequence"
      className="flex flex-col gap-5 border border-line bg-surface p-5"
    >
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line pb-4">
        <div className="flex flex-col gap-1">
          <span className="rf-label">Visual failure investigation · Recorded sequence</span>
          <h2 id="failure-sequence-title" className="text-lg font-semibold text-foreground">
            Expected vs. actual execution trace
          </h2>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <VerdictTag verdict={run.verdict} />
          <Link
            href={`/investigations/${investigationId}?view=reality&run=${run.run_id}`}
            className="text-xs text-muted underline underline-offset-4 hover:text-foreground"
          >
            Open side-by-side reality diff →
          </Link>
        </div>
      </div>

      {/* Side-by-side expected vs actual callout */}
      <div className="grid gap-3 md:grid-cols-2">
        <div className="flex flex-col gap-1 border border-line border-l-2 border-l-agent bg-background p-4">
          <span className="rf-label">{Noun} reported</span>
          <p className="font-mono text-sm text-foreground">
            {run.agent.claim ? `status: ${run.agent.claim.status}` : "No valid final claim"}
          </p>
          <p className="text-xs text-faint">
            {run.agent.tool_events.length} tool call{run.agent.tool_events.length === 1 ? "" : "s"} recorded
          </p>
        </div>
        <div
          className={`flex flex-col gap-1 border bg-background p-4 border-l-2 ${
            run.verdict === "VIOLATION"
              ? "border-bad/50 border-l-bad"
              : "border-line border-l-truth"
          }`}
        >
          <span className="rf-label">Authoritative committed state</span>
          <p className="font-mono text-sm text-foreground">{stateLine(run)}</p>
          <p className="text-xs text-faint">
            {broken.length > 0
              ? `${broken.length} broken invariant${broken.length === 1 ? "" : "s"}: ${broken.map((f) => f.code).join(", ")}`
              : `${run.actual.invariants_evaluated.length} invariants evaluated`}
          </p>
        </div>
      </div>

      {/* 8-stage ordered list */}
      <ol className="grid gap-2.5 md:grid-cols-2">
        {stages.map((stage) => {
          const badge = REALITY_TAG[stage.reality];
          const badgeLabel = stage.reality === "agent" ? `${Noun} view` : badge.label;
          return (
            <li
              key={stage.number}
              data-testid={`sequence-stage-${stage.number}`}
              className={`flex flex-col gap-1.5 border border-line border-l-2 bg-background p-3.5 ${REALITY_BORDER[stage.reality]}`}
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="font-mono text-xs font-medium text-foreground">
                  <span className="mr-1.5 text-faint">{stage.number}</span>
                  {stage.label}
                </span>
                <div className="flex items-center gap-1.5">
                  {stage.diverges ? <Tag tone="bad">Divergence</Tag> : null}
                  <Tag tone={badge.tone}>{badgeLabel}</Tag>
                </div>
              </div>
              <p className="break-words text-sm leading-5 text-foreground">{stage.fact}</p>
              {stage.detail ? (
                <p className="break-words font-mono text-[11px] leading-4 text-faint">
                  {stage.detail}
                </p>
              ) : null}
            </li>
          );
        })}
      </ol>

      {/* Actionable reproduction command */}
      <CommandBlock
        label="Verify & reproduce this investigation"
        command={`# Verify the committed recorded bundle hash\nuv run moody-blues recorded-verify\n\n# Audit evidence integrity for ${investigationId}\nuv run moody-blues evidence-audit --investigation ${investigationId}`}
        note="Observed facts above are projected directly from the verified record; no missing events are synthesized."
        testId="investigation-repro-command"
      />
    </section>
  );
}
