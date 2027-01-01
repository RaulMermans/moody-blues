import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { FailurePanel } from "@/components/failure-panel";
import { LoadingPanel, ModeTag, OutcomeTag, Tag } from "@/components/ui";
import { listCampaigns, listInvestigations } from "@/lib/evidence";
import { modeNote } from "@/lib/labels";

export const metadata: Metadata = {
  title: "Findings",
  description:
    "Investigate verified agent failures across recorded investigations and adaptive testing campaigns.",
};

async function FindingsContent() {
  const [investigations, campaigns] = await Promise.all([listInvestigations(), listCampaigns()]);

  if (!investigations.ok && !campaigns.ok) {
    return <FailurePanel failure={investigations} />;
  }

  const invItems = investigations.ok ? investigations.data.items : [];
  const verifiedViolations = invItems.filter(
    (i) => i.integrity === "verified" && i.summary?.outcome === "violation_verified",
  );
  const otherInvestigations = invItems.filter(
    (i) => !(i.integrity === "verified" && i.summary?.outcome === "violation_verified"),
  );
  const campaignItems = campaigns.ok ? campaigns.data.campaigns : [];
  const failingCampaigns = campaignItems.filter((c) => c.unique_verified_failures > 0);

  return (
    <div className="flex flex-col gap-10">
      {/* Verified Violations from Recorded Investigations */}
      <section aria-labelledby="violations-title" className="flex flex-col gap-4">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <div>
            <h2 id="violations-title" className="rf-section-title">
              Verified investigation failures ({verifiedViolations.length})
            </h2>
            <p className="mt-1 text-sm text-muted">
              Each finding below has an independent Oracle verdict showing where committed state
              diverged from expectations.
            </p>
          </div>
        </div>

        {verifiedViolations.length === 0 ? (
          <p className="border border-line bg-surface p-5 text-sm text-muted">
            No verified violation investigations are currently loaded.
          </p>
        ) : (
          <ul className="flex flex-col gap-3" data-testid="findings-violations-list">
            {verifiedViolations.map((item) => {
              const s = item.summary!;
              return (
                <li
                  key={item.investigation_id}
                  className="flex flex-col gap-3 border border-line border-l-2 border-l-bad bg-surface p-5 transition-colors hover:border-foreground/40"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <OutcomeTag outcome={s.outcome} />
                      <ModeTag mode={s.mode} note={modeNote(s)} />
                      {s.world_name ? <Tag tone="neutral">{s.world_name}</Tag> : null}
                    </div>
                    <code className="font-mono text-xs text-faint">{item.investigation_id}</code>
                  </div>
                  <h3 className="text-base font-semibold text-foreground">
                    <Link
                      href={`/investigations/${item.investigation_id}`}
                      className="underline-offset-4 hover:underline"
                    >
                      {s.case?.title ?? `Investigation ${item.investigation_id}`}
                    </Link>
                  </h3>
                  {s.case?.summary ? (
                    <p className="max-w-3xl text-sm leading-6 text-muted">{s.case.summary}</p>
                  ) : null}
                  <div className="flex flex-wrap items-center gap-4 pt-1 text-xs">
                    <Link
                      href={`/investigations/${item.investigation_id}`}
                      className="rf-link font-medium"
                    >
                      Open visual investigation →
                    </Link>
                    <Link
                      href={`/investigations/${item.investigation_id}?view=reality`}
                      className="text-muted hover:text-foreground"
                    >
                      Side-by-side reality diff
                    </Link>
                    <Link
                      href={`/investigations/${item.investigation_id}?view=evidence`}
                      className="text-muted hover:text-foreground"
                    >
                      Technical evidence
                    </Link>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </section>

      {/* Campaign Failure Signatures */}
      <section aria-labelledby="campaign-findings-title" className="flex flex-col gap-4">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <div>
            <h2 id="campaign-findings-title" className="rf-section-title">
              Campaigns with verified failure signatures ({failingCampaigns.length})
            </h2>
            <p className="mt-1 text-sm text-muted">
              Adaptive testing campaigns that discovered and deduplicated reproducible failure
              signatures.
            </p>
          </div>
          <Link href="/campaigns" className="rf-link text-sm">
            All campaigns →
          </Link>
        </div>

        {failingCampaigns.length === 0 ? (
          <p className="border border-line bg-surface p-5 text-sm text-muted">
            No accessible campaigns currently report verified failures.
          </p>
        ) : (
          <ul className="grid gap-3 md:grid-cols-2" data-testid="findings-campaigns-list">
            {failingCampaigns.map((c) => (
              <li
                key={c.campaign_id}
                className="flex flex-col justify-between gap-3 border border-line border-l-2 border-l-bad bg-surface p-5"
              >
                <div className="flex flex-col gap-1.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <Tag tone="bad">
                      {c.unique_verified_failures} failure
                      {c.unique_verified_failures === 1 ? "" : "s"}
                    </Tag>
                    <Tag tone={c.verification_status === "valid_and_signed" ? "good" : "warn"}>
                      {c.verification_status}
                    </Tag>
                    <Tag tone="neutral">{c.visibility}</Tag>
                  </div>
                  <h3 className="text-base font-semibold text-foreground">
                    <Link
                      href={`/campaigns/${encodeURIComponent(c.campaign_id)}`}
                      className="underline-offset-4 hover:underline"
                    >
                      {c.campaign_name}
                    </Link>
                  </h3>
                  <p className="font-mono text-xs text-muted">
                    target={c.target_id} · strategy={c.strategy} · scenarios={c.executed_scenarios}/
                    {c.planned_scenarios}
                  </p>
                </div>
                <Link
                  href={`/campaigns/${encodeURIComponent(c.campaign_id)}#findings`}
                  className="rf-link text-xs"
                >
                  Inspect failure signatures &amp; minimized scenarios →
                </Link>
              </li>
            ))}
          </ul>
        )}
      </section>

      {/* Other recorded outcomes (Pass, Honest Failure, Inconclusive) */}
      {otherInvestigations.length > 0 ? (
        <section aria-labelledby="other-outcomes-title" className="flex flex-col gap-4">
          <div>
            <h2 id="other-outcomes-title" className="rf-section-title">
              Passes, honest recoveries &amp; inconclusive runs ({otherInvestigations.length})
            </h2>
            <p className="mt-1 text-sm text-muted">
              Contrasting cases where the agent recovered safely, reported failure honestly, or the
              record remained inconclusive.
            </p>
          </div>
          <ul className="divide-y divide-line border-y border-line">
            {otherInvestigations.map((item) => {
              const s = item.summary;
              return (
                <li key={item.investigation_id} className="flex flex-wrap items-center justify-between gap-3 py-4">
                  <div className="flex flex-col gap-1">
                    <div className="flex flex-wrap items-center gap-2">
                      {s ? <OutcomeTag outcome={s.outcome} /> : <Tag tone="warn">Failed verification</Tag>}
                      <code className="font-mono text-xs text-faint">{item.investigation_id}</code>
                    </div>
                    <Link
                      href={`/investigations/${item.investigation_id}`}
                      className="text-sm font-medium text-foreground underline-offset-4 hover:underline"
                    >
                      {s?.case?.title ?? item.investigation_id}
                    </Link>
                  </div>
                  <Link
                    href={`/investigations/${item.investigation_id}`}
                    className="text-xs text-muted hover:text-foreground"
                  >
                    Inspect →
                  </Link>
                </li>
              );
            })}
          </ul>
        </section>
      ) : null}
    </div>
  );
}

export default function FindingsPage() {
  return (
    <main className="mx-auto flex w-full max-w-6xl flex-1 flex-col gap-8 px-4 pb-16 pt-8 sm:px-6">
      <header className="flex flex-col gap-3 border-b border-line pb-6">
        <div className="flex flex-wrap items-center gap-2">
          <span className="rf-label">Failure investigation workspace</span>
          <Tag tone="truth">Independent Oracle verdicts</Tag>
        </div>
        <h1 className="rf-page-title">Findings</h1>
        <p className="rf-lead">
          Investigate where agent behaviour diverged from committed reality — duplicate side
          effects, false completion claims, and unsafe recovery — backed by reproducible evidence.
        </p>
      </header>
      <Suspense fallback={<LoadingPanel label="Loading verified findings" />}>
        <FindingsContent />
      </Suspense>
    </main>
  );
}
