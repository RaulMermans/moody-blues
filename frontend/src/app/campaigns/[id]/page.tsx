import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { CommandBlock } from "@/components/command-block";
import { FailurePanel } from "@/components/failure-panel";
import { ProportionBar, SegmentedBar } from "@/components/metric-bar";
import { Chevron, LoadingPanel, Tag } from "@/components/ui";
import { getCampaign } from "@/lib/evidence";

export const metadata: Metadata = {
  title: "Campaign Detail",
  description:
    "Verified campaign findings, visual breakdowns, reproduction commands, minimization, and cryptographic integrity.",
};

async function CampaignDetail({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const loaded = await getCampaign(id);
  if (!loaded.ok) return <FailurePanel failure={loaded} />;
  const { export: bundle, verification, visibility } = loaded.data;
  const rep = bundle.report;
  const isVerificationValid =
    verification.status === "valid_and_signed" || verification.status === "valid_unsigned";
  const remainingScenarios = Math.max(
    0,
    rep.planned_scenarios - rep.executed_scenarios - rep.interrupted_scenarios,
  );

  return (
    <div className="flex flex-col gap-8">
      {/* Breadcrumb & Level Jump Navigation */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line pb-4">
        <Link href="/campaigns" className="text-sm text-muted hover:text-foreground">
          ← All campaigns
        </Link>
        <nav aria-label="Evidence depth" className="flex flex-wrap items-center gap-4 text-xs text-muted">
          <a href="#level-summary" className="hover:text-foreground">
            1. Summary
          </a>
          <a href="#findings" className="hover:text-foreground">
            2. Investigation &amp; Findings
          </a>
          <a href="#technical-evidence" className="hover:text-foreground">
            3. Technical Evidence
          </a>
        </nav>
        <code className="font-mono text-xs text-faint">{id}</code>
      </div>

      {/* Header */}
      <header className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <Tag tone="neutral">{visibility}</Tag>
          <Tag tone={rep.status === "completed" ? "good" : "warn"}>lifecycle: {rep.status}</Tag>
          <Tag
            tone={
              verification.status === "valid_and_signed"
                ? "good"
                : verification.status === "valid_unsigned"
                  ? "warn"
                  : "bad"
            }
            testId="campaign-verification-status"
          >
            {verification.status}
          </Tag>
          <Tag tone="truth">{bundle.verification_authority}</Tag>
        </div>
        <h1 className="rf-page-title">{rep.campaign_name}</h1>
        <p className="font-mono text-xs text-faint">
          target={bundle.target_id} ({bundle.target_version}) · strategy={bundle.strategy} · seed=
          {bundle.seed} · oracle={rep.oracle_kind}
          {verification.verified_export_sha256
            ? ` · export_sha256=${verification.verified_export_sha256.slice(0, 16)}`
            : ""}
        </p>
      </header>

      {/* Fail-closed verification alert */}
      {!isVerificationValid && (
        <section
          role="alert"
          data-testid="campaign-verification-alert"
          className="border border-bad/60 bg-bad/5 p-5"
        >
          <h2 className="text-base font-semibold text-bad">
            Evidence verification failed ({verification.status})
          </h2>
          <p className="mt-1 text-sm text-muted">
            Cryptographic or accounting verification did not pass for this campaign bundle. Do not
            treat these results as verified evidence.
          </p>
          {verification.issues.length > 0 && (
            <ul className="mt-2 list-disc pl-5 font-mono text-xs text-faint">
              {verification.issues.map((issue) => (
                <li key={`${issue.code}-${issue.message}`}>
                  [{issue.code}] {issue.message}
                </li>
              ))}
            </ul>
          )}
        </section>
      )}

      {/* LEVEL 1: SUMMARY & VISUAL BREAKDOWNS */}
      <section id="level-summary" aria-label="Campaign summary" className="flex flex-col gap-6">
        <div className="grid gap-4 md:grid-cols-2">
          {/* Verdicts breakdown */}
          <div className="flex flex-col gap-4 border border-line bg-surface p-5">
            <div className="flex items-center justify-between gap-2">
              <span className="rf-label">Reliability verdicts</span>
              <span className="font-mono text-xs text-faint">
                {rep.unique_verified_failures} unique failure
                {rep.unique_verified_failures === 1 ? "" : "s"}
              </span>
            </div>
            <SegmentedBar
              ariaLabel={`Verdicts: ${rep.pass_count} PASS, ${rep.violation_count} VIOLATION, ${rep.inconclusive_count} INCONCLUSIVE`}
              segments={[
                { label: "PASS", value: rep.pass_count, tone: "good" },
                { label: "VIOLATION", value: rep.violation_count, tone: "bad" },
                { label: "INCONCLUSIVE", value: rep.inconclusive_count, tone: "warn" },
              ]}
            />
            <p className="text-xs leading-5 text-faint">
              Inconclusive outcomes are never counted as reliable passes. No aggregate reliability
              score is computed.
            </p>
          </div>

          {/* Execution & Fault Delivery */}
          <div className="flex flex-col gap-4 border border-line bg-surface p-5">
            <span className="rf-label">Execution &amp; fault exposure</span>
            <SegmentedBar
              ariaLabel={`Scenarios: ${rep.executed_scenarios} executed, ${rep.interrupted_scenarios} interrupted, ${remainingScenarios} remaining`}
              segments={[
                { label: "Executed", value: rep.executed_scenarios, tone: "truth" },
                { label: "Interrupted", value: rep.interrupted_scenarios, tone: "warn" },
                { label: "Untested", value: remainingScenarios, tone: "neutral" },
              ]}
            />
            <div className="grid gap-3 pt-1">
              <ProportionBar
                label="Fault rules delivered"
                value={rep.delivered_fault_rules}
                max={rep.scheduled_fault_rules}
                tone="agent"
                detail={`${rep.delivered_fault_events} events`}
              />
              <ProportionBar
                label="Observed operation coverage"
                value={Math.round(rep.operation_coverage * 100)}
                max={100}
                tone="truth"
              />
              <ProportionBar
                label="Delivered fault-kind coverage"
                value={Math.round(rep.delivered_fault_coverage * 100)}
                max={100}
                tone="agent"
              />
            </div>
          </div>
        </div>

        {/* Key facts strip */}
        <dl className="grid gap-4 border border-line bg-surface p-5 sm:grid-cols-2 lg:grid-cols-4">
          <div className="flex flex-col gap-1">
            <dt className="rf-label">Reproduction</dt>
            <dd className="font-mono text-sm text-foreground">
              {rep.reproduction_succeeded} / {rep.reproduction_attempted} reproduced
            </dd>
            <dd className="text-xs text-faint">{rep.minimized_failure_cases} minimized</dd>
          </div>
          <div className="flex flex-col gap-1">
            <dt className="rf-label">Execution budget</dt>
            <dd className="font-mono text-sm text-foreground">
              {rep.total_tool_calls} tool calls
            </dd>
            <dd className="text-xs text-faint">{rep.elapsed_seconds}s wall time</dd>
          </div>
          <div className="flex flex-col gap-1">
            <dt className="rf-label">Producer attribution</dt>
            <dd className="break-all font-mono text-xs text-foreground">
              {verification.signer_key_id
                ? `${verification.producer_id ?? "unknown"} (${verification.signer_key_id})`
                : "Unsigned evidence"}
            </dd>
            <dd className="text-xs text-faint">Trust model: {bundle.trust_model}</dd>
          </div>
          <div className="flex flex-col gap-1">
            <dt className="rf-label">Failure breakdown</dt>
            <dd className="font-mono text-sm text-foreground">
              {rep.fault_induced_failures} fault-induced · {rep.baseline_agent_defects} baseline
            </dd>
            <dd className="text-xs text-faint">
              {rep.stop_reason ? `Stop: ${rep.stop_reason}` : "Completed within budget"}
            </dd>
          </div>
        </dl>
      </section>

      {/* LEVEL 2: INVESTIGATION & VERIFIED FINDINGS */}
      <section className="flex flex-col gap-4" aria-labelledby="findings">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h2 id="findings" className="rf-section-title">
            Verified failure signatures ({rep.failure_signatures.length})
          </h2>
          <span className="font-mono text-xs text-faint">
            Level 2 · Investigation &amp; reproduction
          </span>
        </div>

        {rep.failure_signatures.length === 0 ? (
          <p className="border border-line bg-surface p-5 text-sm text-muted">
            No verified violations recorded in this campaign.
          </p>
        ) : (
          <ul className="flex flex-col gap-3">
            {rep.failure_signatures.map((sig) => (
              <li
                key={sig.signature_id}
                className="flex flex-col gap-3 border border-line border-l-2 border-l-bad bg-surface p-5"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <code className="font-mono text-sm font-medium text-foreground">
                      {sig.signature_id}
                    </code>
                    <Tag tone="bad">{sig.severity}</Tag>
                    <Tag tone="neutral">{sig.classification}</Tag>
                    {sig.reproduced !== null && (
                      <Tag tone={sig.reproduced ? "good" : "warn"}>
                        {sig.reproduced ? "reproduced" : "not reproduced"}
                      </Tag>
                    )}
                  </div>
                  <span className="font-mono text-xs text-faint">
                    {sig.occurrences} occurrence{sig.occurrences === 1 ? "" : "s"}
                  </span>
                </div>
                <dl className="grid gap-3 text-xs sm:grid-cols-2">
                  <div>
                    <dt className="text-faint">Fault combination</dt>
                    <dd className="mt-0.5 font-mono text-foreground">{sig.fault_combination}</dd>
                  </div>
                  <div>
                    <dt className="text-faint">Broken invariants / checks</dt>
                    <dd className="mt-0.5 font-mono text-foreground">
                      {sig.invariants_or_checks.join(", ")}
                    </dd>
                  </div>
                </dl>
                {sig.minimized_spec_sha256 ? (
                  <p className="font-mono text-xs text-muted">
                    Minimized scenario SHA-256: {sig.minimized_spec_sha256.slice(0, 16)}
                  </p>
                ) : null}
              </li>
            ))}
          </ul>
        )}
      </section>

      {/* Minimized scenarios */}
      {bundle.minimizations.length > 0 && (
        <section className="flex flex-col gap-3" aria-labelledby="minimizations">
          <h2 id="minimizations" className="rf-section-title">
            Minimized scenarios
          </h2>
          <ul className="grid gap-3 sm:grid-cols-2">
            {bundle.minimizations.map((m) => (
              <li
                key={`${m.signature_id}-${m.minimized_spec_sha256}`}
                className="flex flex-col gap-1.5 border border-line bg-surface p-4 font-mono text-xs"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="text-foreground">{m.signature_id}</span>
                  <Tag tone={m.reduction_achieved ? "good" : "neutral"}>
                    {m.reduction_achieved ? "reduced" : "minimal"}
                  </Tag>
                </div>
                <p className="text-muted">
                  Faults: {m.original_fault_count} → {m.minimized_fault_count}
                </p>
                <p className="text-faint">sha256: {m.minimized_spec_sha256.slice(0, 20)}</p>
              </li>
            ))}
          </ul>
        </section>
      )}

      {/* Actionable Reproduction & Offline Verification */}
      <section aria-labelledby="repro-heading" className="flex flex-col gap-3">
        <h2 id="repro-heading" className="rf-section-title">
          Verify &amp; reproduce locally
        </h2>
        <CommandBlock
          label="Offline verification & reproduction commands"
          command={`# Verify cryptographic integrity & accounting offline\nuv run moody-blues campaign-verify --target ./campaigns/${id}/manifest.json --keyring ./trusted-keyring.json\n\n# Inspect full structured report\nuv run moody-blues campaign-report --campaign-dir ./campaigns/${id}`}
          note="Reproducing a campaign requires the matching environment descriptor and seed recorded in this bundle."
        />
      </section>

      {/* Uncertainty & Attribution limits */}
      <section
        className="flex flex-col gap-2 border-t border-line pt-6"
        aria-labelledby="uncertainty"
      >
        <h2 id="uncertainty" className="rf-section-title">
          Uncertainty, untested conditions &amp; attribution limits
        </h2>
        <p className="text-sm leading-6 text-muted">{bundle.uncertainty_statement}</p>
        <p className="text-xs leading-5 text-faint">{verification.attribution_note}</p>
        {rep.uncertainty_notes.length > 0 && (
          <ul className="flex list-disc flex-col gap-1 pl-5 text-sm text-muted">
            {rep.uncertainty_notes.map((n) => (
              <li key={n}>{n}</li>
            ))}
          </ul>
        )}
        {rep.remaining_unexplored_conditions.length > 0 && (
          <p className="font-mono text-xs text-faint">
            Unexplored: {rep.remaining_unexplored_conditions.slice(0, 12).join(", ")}
          </p>
        )}
      </section>

      {/* LEVEL 3: TECHNICAL EVIDENCE (Progressive Disclosure) */}
      <details id="technical-evidence" className="rf-fold" data-testid="campaign-technical-evidence">
        <summary>
          <Chevron />
          <span className="rf-fold-title">Level 3 · Technical evidence, digests &amp; accounting</span>
          <span className="rf-fold-meta">
            {verification.checks_passed.length} verification checks · seed {bundle.seed}
          </span>
        </summary>
        <div className="rf-fold-body flex flex-col gap-4">
          <dl className="grid gap-3 font-mono text-xs sm:grid-cols-2">
            <div>
              <dt className="text-faint">Campaign spec SHA-256</dt>
              <dd className="mt-0.5 break-all text-foreground">{bundle.campaign_spec_sha256}</dd>
            </div>
            <div>
              <dt className="text-faint">Verified export SHA-256</dt>
              <dd className="mt-0.5 break-all text-foreground">
                {verification.verified_export_sha256 ?? "n/a"}
              </dd>
            </div>
            <div>
              <dt className="text-faint">Checks passed</dt>
              <dd className="mt-0.5 text-muted">
                {verification.checks_passed.join(", ") || "none"}
              </dd>
            </div>
            {bundle.budget_accounting ? (
              <div>
                <dt className="text-faint">Budget accounting</dt>
                <dd className="mt-0.5 text-muted">
                  executions={bundle.budget_accounting.total_executions} (primary{" "}
                  {bundle.budget_accounting.primary_executions}, repro{" "}
                  {bundle.budget_accounting.reproduction_executions}, min{" "}
                  {bundle.budget_accounting.minimization_executions}) · calls=
                  {bundle.budget_accounting.total_tool_calls} · model_calls=
                  {bundle.budget_accounting.model_calls_used}
                </dd>
              </div>
            ) : null}
          </dl>
          <p className="text-xs leading-5 text-faint">
            Cryptographic note: A valid Ed25519 signature confirms that the manifest and referenced
            export bytes have not been altered since signing by the named producer key. It does not
            independently prove that a producer&apos;s assertions are true.
          </p>
        </div>
      </details>
    </div>
  );
}

export default function CampaignDetailPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  return (
    <main className="mx-auto flex w-full max-w-6xl flex-1 flex-col gap-6 px-4 pb-16 pt-8 sm:px-6">
      <Suspense fallback={<LoadingPanel label="Loading campaign detail" />}>
        <CampaignDetail params={params} />
      </Suspense>
    </main>
  );
}
