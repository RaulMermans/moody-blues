import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { FailurePanel } from "@/components/failure-panel";
import { LoadingPanel, Tag } from "@/components/ui";
import { getCampaign } from "@/lib/evidence";

export const metadata: Metadata = {
  title: "Campaign Detail · MOODY BLUES",
  description: "Verified campaign findings, budget accounting, minimization, and integrity status.",
};

async function CampaignDetail({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const loaded = await getCampaign(id);
  if (!loaded.ok) return <FailurePanel failure={loaded} />;
  const { export: bundle, verification, visibility } = loaded.data;
  const rep = bundle.report;
  const isVerificationValid =
    verification.status === "valid_and_signed" || verification.status === "valid_unsigned";

  return (
    <div className="flex flex-col gap-8">
      <div className="flex items-center justify-between">
        <Link
          href="/campaigns"
          className="text-sm text-muted hover:text-foreground focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-truth"
        >
          ← All campaigns
        </Link>
        <code className="font-mono text-xs text-faint">{id}</code>
      </div>
      <header className="flex flex-col gap-1">
        <h1 className="text-2xl font-semibold tracking-tight text-foreground">
          {rep.campaign_name}
        </h1>
        <p className="font-mono text-xs text-faint">
          visibility={visibility} · target={bundle.target_id} ({bundle.target_version}) · strategy=
          {bundle.strategy} · seed={bundle.seed}
          {verification.verified_export_sha256
            ? ` · export_sha256=${verification.verified_export_sha256.slice(0, 16)}`
            : ""}
        </p>
      </header>
      {!isVerificationValid && (
        <section
          role="alert"
          data-testid="campaign-verification-alert"
          className="border border-bad/50 bg-bad/5 p-5"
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
      <section className="flex flex-col gap-3" aria-label="Campaign summary">
        <div className="flex flex-wrap items-center gap-2">
          <Tag tone={rep.status === "completed" ? "good" : "warn"}>{rep.status}</Tag>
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
          <Tag tone="neutral">{bundle.trust_model}</Tag>
        </div>
        <dl className="grid gap-x-6 gap-y-2 text-sm sm:grid-cols-2">
          <div>
            <dt className="text-faint">Scenarios (executed / planned)</dt>
            <dd className="font-mono text-foreground">
              {rep.executed_scenarios} / {rep.planned_scenarios} (interrupted:{" "}
              {rep.interrupted_scenarios})
            </dd>
          </div>
          <div>
            <dt className="text-faint">Fault rules (delivered / scheduled)</dt>
            <dd className="font-mono text-foreground">
              {rep.delivered_fault_rules} / {rep.scheduled_fault_rules} (
              {Math.round(rep.delivered_fault_rate * 100)}%, {rep.delivered_fault_events} delivery
              events)
            </dd>
          </div>
          <div>
            <dt className="text-faint">Verdicts (PASS / VIOLATION / INCONCLUSIVE)</dt>
            <dd className="font-mono text-foreground">
              {rep.pass_count} / {rep.violation_count} / {rep.inconclusive_count}
            </dd>
          </div>
          <div>
            <dt className="text-faint">Budget &amp; reproduction</dt>
            <dd className="font-mono text-foreground">
              {rep.total_tool_calls} tool calls · {rep.elapsed_seconds}s · reproduced{" "}
              {rep.reproduction_succeeded}/{rep.reproduction_attempted} · minimized{" "}
              {rep.minimized_failure_cases}
            </dd>
          </div>
          <div>
            <dt className="text-faint">Producer attribution</dt>
            <dd className="font-mono text-xs text-foreground">
              {verification.signer_key_id
                ? `${verification.producer_id ?? "unknown"} (${verification.signer_key_id})`
                : "Unsigned evidence"}
            </dd>
          </div>
          <div>
            <dt className="text-faint">Coverage (observed ops / delivered fault kinds)</dt>
            <dd className="font-mono text-foreground">
              {Math.round(rep.operation_coverage * 100)}% /{" "}
              {Math.round(rep.delivered_fault_coverage * 100)}%
            </dd>
          </div>
        </dl>
      </section>

      <section className="flex flex-col gap-3" aria-labelledby="findings">
        <h2 id="findings" className="rf-section-title">
          Verified failure signatures ({rep.failure_signatures.length})
        </h2>
        {rep.failure_signatures.length === 0 ? (
          <p className="text-sm text-muted">No verified violations recorded in this campaign.</p>
        ) : (
          <ul className="flex flex-col border-t border-line">
            {rep.failure_signatures.map((sig) => (
              <li key={sig.signature_id} className="flex flex-col gap-1 border-b border-line py-4">
                <div className="flex flex-wrap items-center gap-2">
                  <code className="font-mono text-xs text-foreground">{sig.signature_id}</code>
                  <Tag tone="bad">{sig.severity}</Tag>
                  <Tag tone="neutral">{sig.classification}</Tag>
                  {sig.reproduced !== null && (
                    <Tag tone={sig.reproduced ? "good" : "warn"}>
                      {sig.reproduced ? "reproduced" : "not reproduced"}
                    </Tag>
                  )}
                </div>
                <p className="font-mono text-xs text-muted">
                  combo={sig.fault_combination} · rules={sig.invariants_or_checks.join(", ")} ·
                  occurrences={sig.occurrences}
                  {sig.minimized_spec_sha256
                    ? ` · minimized=${sig.minimized_spec_sha256.slice(0, 12)}`
                    : ""}
                </p>
              </li>
            ))}
          </ul>
        )}
      </section>

      {bundle.minimizations.length > 0 && (
        <section className="flex flex-col gap-2" aria-labelledby="minimizations">
          <h2 id="minimizations" className="rf-section-title">
            Minimized scenarios
          </h2>
          <ul className="flex list-disc flex-col gap-1 pl-5 font-mono text-xs text-muted">
            {bundle.minimizations.map((m) => (
              <li key={`${m.signature_id}-${m.minimized_spec_sha256}`}>
                {m.signature_id}: faults {m.original_fault_count} → {m.minimized_fault_count} (
                {m.reduction_achieved ? "reduced" : "minimal"}) · sha=
                {m.minimized_spec_sha256.slice(0, 16)}
              </li>
            ))}
          </ul>
        </section>
      )}

      <section className="flex flex-col gap-2" aria-labelledby="uncertainty">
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
    </div>
  );
}

export default function CampaignDetailPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  return (
    <main className="mx-auto flex w-full max-w-4xl flex-col gap-6 px-6 py-10">
      <Suspense fallback={<LoadingPanel label="Loading campaign detail" />}>
        <CampaignDetail params={params} />
      </Suspense>
    </main>
  );
}
