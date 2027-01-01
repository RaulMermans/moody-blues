import type { Metadata } from "next";
import { Suspense } from "react";

import { CampaignDashboard } from "@/components/campaign-dashboard";
import { FailurePanel } from "@/components/failure-panel";
import { LoadingPanel, Tag } from "@/components/ui";
import { listCampaigns } from "@/lib/evidence";

export const metadata: Metadata = {
  title: "Campaigns",
  description:
    "Configure and inspect adaptive reliability testing campaigns, observed coverage, and cryptographic verification.",
};

async function CampaignsLoaded({
  searchParams,
}: {
  searchParams: Promise<{ tab?: string }>;
}) {
  const [params, loaded] = await Promise.all([searchParams, listCampaigns()]);
  if (!loaded.ok) return <FailurePanel failure={loaded} />;
  const initialTab = params.tab === "configure" ? "configure" : "overview";
  return (
    <CampaignDashboard
      campaigns={loaded.data.campaigns}
      accessRole={loaded.data.access_role}
      initialTab={initialTab}
    />
  );
}

export default function CampaignsPage({
  searchParams,
}: {
  searchParams: Promise<{ tab?: string }>;
}) {
  return (
    <main className="mx-auto flex w-full max-w-6xl flex-1 flex-col gap-8 px-4 pb-16 pt-8 sm:px-6">
      <header className="flex flex-col gap-3 border-b border-line pb-6">
        <div className="flex flex-wrap items-center gap-2">
          <span className="rf-label">Adaptive reliability testing</span>
          <Tag tone="neutral">Read-only evidence API</Tag>
          <Tag tone="truth">No aggregate score</Tag>
        </div>
        <h1 className="rf-page-title">Testing Campaigns</h1>
        <p className="rf-lead">
          Inspect dynamically generated fault campaigns, delivered fault coverage, verified
          failures, and cryptographic producer attribution — or generate a CLI workflow for a new
          campaign.
        </p>
      </header>
      <Suspense fallback={<LoadingPanel label="Loading campaign evidence" />}>
        <CampaignsLoaded searchParams={searchParams} />
      </Suspense>
    </main>
  );
}
