import Link from "next/link";
import { Suspense } from "react";

import { FailurePanel } from "@/components/failure-panel";
import { HashFocus } from "@/components/hash-focus";
import { InvestigationListView } from "@/components/investigation-list";
import {
  type DemoWalkthroughData,
  PublicDemoWalkthrough,
} from "@/components/public-demo-walkthrough";
import { StatusPanel } from "@/components/status-panel";
import { Chevron, Eyebrow, LoadingPanel, Tag } from "@/components/ui";
import { firstDivergence, sealFromRun } from "@/design/model";
import { actsAfterFault, firstFault } from "@/design/outcome";
import { disclosureLine, stateLine } from "@/design/story";
import { getRun, listCampaigns, listInvestigations } from "@/lib/evidence";
import type { StudyContext } from "@/lib/evidence-types";
import { FAULT_LABEL, humanize, STRATEGY_LABEL } from "@/lib/labels";

const CONCEPTS = [
  {
    num: "01",
    title: "What the agent tried to accomplish",
    body: "Every run starts with an explicit objective and allowed tools — such as creating a customer record, reserving stock, or submitting a job.",
  },
  {
    num: "02",
    title: "What failure Moody Blues introduced",
    body: "A deterministic fault is injected at the tool boundary: a phantom timeout after a real write, a stale read, or a partial failure.",
  },
  {
    num: "03",
    title: "What actually happened",
    body: "An independent Oracle inspects committed state — catching duplicates, false completion claims, and unsafe recovery regardless of what the agent reported.",
  },
] as const;

const REPOSITORY = "https://github.com/RaulMermans/moody-blues/blob/main";
const METHODOLOGY = `${REPOSITORY}/docs/evaluations/methodology.md`;
const LIMITATIONS = `${REPOSITORY}/docs/evaluation-and-limitations.md`;

async function GuidedDemo() {
  const list = await listInvestigations();
  const lead = list.ok
    ? list.data.items.find((i) => i.summary?.case?.kind === "verified_violation")?.summary
    : undefined;
  const primary = lead?.case?.primary_run_id;
  const run = lead && primary ? await getRun(lead.investigation_id, primary) : null;
  const shown = run?.ok ? run.data : null;

  if (!lead || !shown) {
    return (
      <section className="border border-line bg-surface p-5" data-testid="signature">
        <p className="text-sm text-muted">
          No recorded demonstration investigation is currently loaded from the evidence API.
        </p>
      </section>
    );
  }

  const divergence = firstDivergence(shown);
  const fault = firstFault(shown);
  const broken = shown.actual.findings
    .filter((f) => f.severity === "violation")
    .map((f) => humanize(f.code));

  const data: DemoWalkthroughData = {
    investigationId: lead.investigation_id,
    runId: shown.run_id,
    caseTitle: lead.case?.title ?? "Verified failure investigation",
    models: shown.reported_models,
    taskPrompt:
      shown.agent.mission?.text ??
      "Create one new customer record with the specified attributes and verify that it exists.",
    expectedOutcome: `Every rule the Oracle checks holds in committed state (${shown.actual.invariants_evaluated.length} evaluated), and the final status claim matches what was actually saved.`,
    injectedFaultSummary: fault?.fault_injected
      ? `Injected fault: ${FAULT_LABEL[fault.fault_injected] ?? humanize(fault.fault_injected)} (call #${fault.call_seq}).`
      : `${shown.faults_delivered} controlled faults delivered during tool execution.`,
    deliveredSummary: divergence?.agent_saw ?? fault?.delivered_summary ?? "Misleading tool response delivered",
    actualAtFaultSummary: divergence?.actually ?? "Authoritative state diverged from delivered response",
    agentReactionSummary: `After the injected failure, the agent ${actsAfterFault(shown)}.`,
    claimStatus: shown.agent.claim ? shown.agent.claim.status : "no valid claim",
    actualStateLine: stateLine(shown),
    disclosure: disclosureLine(shown),
    verdict: shown.verdict,
    seal: sealFromRun(shown),
    brokenInvariants: broken,
    callCount: shown.agent.tool_events.length,
    faultsDelivered: shown.faults_delivered,
  };

  return <PublicDemoWalkthrough data={data} />;
}

async function ActivitySnapshot() {
  const [investigations, campaigns] = await Promise.all([listInvestigations(), listCampaigns()]);

  const verifiedInvestigations = investigations.ok
    ? investigations.data.items.filter((i) => i.integrity === "verified")
    : [];
  const violationInvestigations = verifiedInvestigations.filter(
    (i) => i.summary?.outcome === "violation_verified",
  ).length;
  const campaignItems = campaigns.ok ? campaigns.data.campaigns : [];
  const campaignFailures = campaignItems.reduce((sum, c) => sum + c.unique_verified_failures, 0);

  return (
    <section aria-labelledby="activity-title" className="grid gap-4 md:grid-cols-3">
      <h2 id="activity-title" className="sr-only">
        Current testing activity
      </h2>

      <Link
        href="/findings"
        className="group flex flex-col justify-between gap-3 border border-line bg-surface p-5 transition-colors hover:border-foreground/40"
      >
        <div className="flex items-center justify-between gap-2">
          <span className="rf-label">Recorded investigations</span>
          <Tag tone={violationInvestigations > 0 ? "bad" : "neutral"}>
            {violationInvestigations} verified violation{violationInvestigations === 1 ? "" : "s"}
          </Tag>
        </div>
        <p className="font-mono text-2xl font-semibold tabular-nums text-foreground">
          {verifiedInvestigations.length}
        </p>
        <p className="text-xs leading-5 text-muted group-hover:text-foreground">
          Explore side-by-side failure timelines and independent Oracle verdicts →
        </p>
      </Link>

      <Link
        href="/campaigns"
        className="group flex flex-col justify-between gap-3 border border-line bg-surface p-5 transition-colors hover:border-foreground/40"
      >
        <div className="flex items-center justify-between gap-2">
          <span className="rf-label">Adaptive campaigns</span>
          <Tag tone={campaignFailures > 0 ? "bad" : "good"}>
            {campaignFailures} unique failure{campaignFailures === 1 ? "" : "s"}
          </Tag>
        </div>
        <p className="font-mono text-2xl font-semibold tabular-nums text-foreground">
          {campaignItems.length}
        </p>
        <p className="text-xs leading-5 text-muted group-hover:text-foreground">
          Inspect dynamic fault campaigns, coverage, and CLI generator →
        </p>
      </Link>

      <Link
        href="/connections"
        className="group flex flex-col justify-between gap-3 border border-line bg-surface p-5 transition-colors hover:border-foreground/40"
      >
        <div className="flex items-center justify-between gap-2">
          <span className="rf-label">Connect your agent</span>
          <Tag tone="truth">5 integration paths</Tag>
        </div>
        <p className="font-mono text-2xl font-semibold text-foreground">SDK · MCP · CLI</p>
        <p className="text-xs leading-5 text-muted group-hover:text-foreground">
          Follow the 6-step developer onboarding to test your own agent →
        </p>
      </Link>
    </section>
  );
}

function StudyNote({ study }: { study: StudyContext }) {
  const rows = Object.keys(study.units_planned);
  return (
    <section aria-labelledby="study" className="border-t border-line pt-5" data-testid="study-note">
      <Eyebrow>Registered benchmark · {study.manifest_id}</Eyebrow>
      <h2 id="study" className="mt-2 font-mono text-sm text-foreground">
        {study.conclusion}
      </h2>
      <p className="mt-2 max-w-3xl text-sm leading-6 text-muted">
        Adaptive investigation did not beat fixed tests in the registered comparison. MOODY BLUES
        can find and verify real failures; this benchmark does not show that adapting finds more of
        them. The Investigator stays experimental, and a later local benchmark was inconclusive.{" "}
        <a href={LIMITATIONS} className="rf-link">
          Evaluation and limitations
        </a>
      </p>
      <ul className="mt-2 flex flex-wrap gap-x-6 gap-y-1 font-mono text-xs text-muted">
        {rows.map((strategy) => (
          <li key={strategy}>
            {STRATEGY_LABEL[strategy] ?? strategy}: {study.units_with_verified_discovery[strategy]} of{" "}
            {study.units_planned[strategy]} found a verified failure
          </li>
        ))}
      </ul>
    </section>
  );
}

async function EvidenceSection() {
  const list = await listInvestigations();
  if (!list.ok) return <FailurePanel failure={list} />;
  return (
    <>
      <section id="investigations" aria-labelledby="investigations-title" className="flex flex-col gap-3">
        <div className="rf-section-head">
          <div>
            <h2 id="investigations-title" className="rf-section-title">
              Recorded investigations
            </h2>
            <p className="mt-1 text-sm text-muted">
              Real past executions exported with SHA-256 hashes. None of them is running now.
            </p>
          </div>
          <Link href="/findings" className="rf-link text-sm">
            View all findings →
          </Link>
        </div>
        <InvestigationListView items={list.data.items} />
      </section>
      {list.data.study ? <StudyNote study={list.data.study} /> : null}
    </>
  );
}

export default function Home() {
  return (
    <main className="mx-auto flex w-full max-w-6xl flex-1 flex-col gap-12 px-4 pb-16 pt-8 sm:px-6 sm:pt-12">
      {/* Hero: clear 30-second product positioning */}
      <header className="flex flex-col gap-5 border-b border-line pb-10" data-testid="hero">
        <div className="flex flex-wrap items-center gap-2">
          <span className="rf-label">Agent reliability platform</span>
          <Tag tone="neutral">Deterministic fault injection</Tag>
          <Tag tone="truth">Independent Oracle</Tag>
        </div>
        <h1 className="max-w-4xl font-[var(--rf-font-display)] text-3xl font-semibold leading-[1.06] tracking-[-0.02em] text-foreground sm:text-5xl">
          Test how your AI agents behave when things go wrong.
        </h1>
        <p className="max-w-2xl text-base leading-7 text-muted sm:text-lg">
          Moody Blues deliberately introduces controlled failures into agent workflows and checks
          whether the agent handled them correctly — independently of what the agent reported.
        </p>
        <div className="flex flex-wrap items-center gap-3 pt-1">
          <a href="#demo-walkthrough" className="rf-cta">
            Explore a real failure <span aria-hidden>↓</span>
          </a>
          <Link href="/connections" className="rf-cta rf-cta-quiet">
            Connect your agent <span aria-hidden>→</span>
          </Link>
          <Link
            href="/campaigns"
            className="inline-flex min-h-11 items-center px-3 text-sm text-muted transition-colors hover:text-foreground"
          >
            Browse campaigns
          </Link>
        </div>

        {/* Three core concepts */}
        <ol className="mt-4 grid gap-4 border-t border-line pt-6 md:grid-cols-3">
          {CONCEPTS.map((c) => (
            <li key={c.num} className="flex flex-col gap-1.5">
              <span className="font-mono text-xs text-faint">{c.num}</span>
              <h2 className="text-sm font-semibold text-foreground">{c.title}</h2>
              <p className="text-sm leading-6 text-muted">{c.body}</p>
            </li>
          ))}
        </ol>
      </header>

      {/* Flagship interactive guided demo built from real recorded evidence */}
      <Suspense fallback={<LoadingPanel label="Loading recorded failure walkthrough" />}>
        <GuidedDemo />
      </Suspense>

      {/* Current testing activity snapshot */}
      <Suspense fallback={<LoadingPanel label="Loading testing activity summary" />}>
        <ActivitySnapshot />
      </Suspense>

      {/* Methodological honesty fold */}
      <details id="method" className="rf-fold" data-testid="method">
        <summary>
          <Chevron />
          <span className="rf-fold-title">What a verdict does and does not show</span>
          <span className="rf-fold-meta">State verification vs. causal claims</span>
        </summary>
        <div className="rf-fold-body">
          <p className="rf-body">
            A verdict states what is true of one run&apos;s committed state. It does not say why. A
            delivered fault is exposure, and saying a fault raised the chance of a failure needs a
            registered contrast against a clean control. A rerun is not a control. An investigation
            record holds no such contrast, so its page says that instead of guessing.{" "}
            <a href={METHODOLOGY} className="rf-link">
              Evaluation methodology
            </a>
          </p>
        </div>
      </details>

      {/* Recorded investigations list + study note */}
      <Suspense
        fallback={
          <div className="min-h-screen">
            <LoadingPanel label="Loading investigations from the evidence API" />
          </div>
        }
      >
        <EvidenceSection />
      </Suspense>

      <StatusPanel />
      <HashFocus />
    </main>
  );
}
