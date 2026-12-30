import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { FailurePanel } from "@/components/failure-panel";
import { LoadingPanel, Tag } from "@/components/ui";
import { listCampaigns } from "@/lib/evidence";

export const metadata: Metadata = {
  title: "Campaigns · MOODY BLUES",
  description: "Completed adaptive testing campaign evidence, coverage, and cryptographic attribution.",
};

async function CampaignList() {
  const loaded = await listCampaigns();
  if (!loaded.ok) return <FailurePanel failure={loaded} />;
  const { campaigns } = loaded.data;

  if (campaigns.length === 0) {
    return (
      <p className="text-sm leading-6 text-muted" data-testid="campaigns-empty">
        No exported campaigns found in the configured read-only evidence directory. Run{" "}
        <code className="font-mono text-xs text-foreground">moody-blues campaign-run</code> and
        export to <code className="font-mono text-xs text-foreground">campaigns/&lt;id&gt;/</code>{" "}
        to inspect results here.
      </p>
    );
  }

  return (
    <ol className="flex flex-col border-t border-line" data-testid="campaigns-list">
      {campaigns.map((c) => (
        <li
          key={c.campaign_id}
          className="flex flex-col gap-2 border-b border-line py-5"
          data-testid="campaign-row"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <Link
              href={`/campaigns/${encodeURIComponent(c.campaign_id)}`}
              className="text-base font-medium text-foreground underline-offset-4 hover:underline"
            >
              {c.campaign_name}
            </Link>
            <div className="flex flex-wrap items-center gap-2">
              <Tag tone={c.unique_verified_failures > 0 ? "bad" : "good"}>
                {c.unique_verified_failures} failure{c.unique_verified_failures === 1 ? "" : "s"}
              </Tag>
              <Tag
                tone={
                  c.verification_status === "valid_and_signed"
                    ? "good"
                    : c.verification_status === "valid_unsigned"
                      ? "warn"
                      : "bad"
                }
              >
                {c.verification_status}
              </Tag>
            </div>
          </div>
          <p className="font-mono text-xs leading-5 text-muted">
            {c.campaign_id} · target={c.target_id} ({c.target_kind}) · strategy={c.strategy} ·{" "}
            scenarios={c.executed_scenarios}/{c.planned_scenarios} · delivered_rules=
            {c.delivered_fault_rules}/{c.scheduled_fault_rules} · authority=
            {c.verification_authority}
            {c.signer_key_id ? ` · signer=${c.signer_key_id}` : ""}
          </p>
        </li>
      ))}
    </ol>
  );
}

export default function CampaignsPage() {
  return (
    <main className="mx-auto flex w-full max-w-4xl flex-col gap-8 px-6 py-10">
      <header className="flex flex-col gap-2">
        <p className="font-mono text-xs uppercase tracking-wider text-faint">
          Read-only campaign evidence
        </p>
        <h1 className="text-2xl font-semibold tracking-tight text-foreground">
          Testing Campaigns
        </h1>
        <p className="text-sm leading-6 text-muted">
          Observed coverage, verified failures, budget accounting, and cryptographic producer
          attribution. No aggregate reliability score is computed; untested conditions and
          undelivered faults remain explicit.
        </p>
      </header>
      <Suspense fallback={<LoadingPanel label="Loading campaign evidence" />}>
        <CampaignList />
      </Suspense>
    </main>
  );
}
