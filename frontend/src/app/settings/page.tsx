import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { SettingsSessionPanel } from "@/components/settings-session";
import { StatusPanel } from "@/components/status-panel";
import { LoadingPanel, Tag } from "@/components/ui";
import { listCampaigns, operatorToken } from "@/lib/evidence";

export const metadata: Metadata = {
  title: "Settings",
  description:
    "Manage operator session access, inspect backend integration readiness, and review supported configuration boundaries.",
};

async function AccessGate() {
  const [token, campaigns] = await Promise.all([operatorToken(), listCampaigns()]);
  const accessRole = campaigns.ok ? campaigns.data.access_role : token ? "operator" : "public_demo";
  return <SettingsSessionPanel signedIn={Boolean(token)} accessRole={accessRole} />;
}

const CONFIG_BOUNDARIES = [
  {
    area: "Operator & campaign access",
    managedBy: "Web session (HttpOnly cookie) or server env",
    detail: "Operator and campaign-reader tokens stay strictly server-side and never enter browser bundles.",
  },
  {
    area: "Provider credentials & spend caps",
    managedBy: "Server environment & CLI spend ledger",
    detail: "Model provider API keys and live budgets are configured strictly server-side, never from the browser.",
  },
  {
    area: "Campaign execution & signing keys",
    managedBy: "CLI (campaign-run, evidence-keygen, campaign-sign)",
    detail: "Ed25519 private keys stay local on the producer host; only public keyrings are shared for verification.",
  },
  {
    area: "Sandbox image & containment",
    managedBy: "Digest-pinned Docker configuration",
    detail: "Generated and external agent code runs only in a network-disabled disposable container.",
  },
] as const;

export default function SettingsPage() {
  return (
    <main className="mx-auto flex w-full max-w-6xl flex-1 flex-col gap-10 px-4 pb-16 pt-8 sm:px-6">
      <header className="flex flex-col gap-3 border-b border-line pb-6">
        <div className="flex flex-wrap items-center gap-2">
          <span className="rf-label">Configuration &amp; access</span>
          <Tag tone="neutral">Fail-closed defaults</Tag>
        </div>
        <h1 className="rf-page-title">Settings</h1>
        <p className="rf-lead">
          Manage your operator session and inspect real backend readiness. Security-sensitive
          configuration remains server-side and CLI-driven.
        </p>
      </header>

      <Suspense fallback={<LoadingPanel label="Checking operator session and access scope" />}>
        <AccessGate />
      </Suspense>

      <StatusPanel />

      <section aria-labelledby="boundaries-title" className="flex flex-col gap-4">
        <h2 id="boundaries-title" className="rf-section-title">
          Supported configuration boundaries
        </h2>
        <div className="grid gap-3 md:grid-cols-2">
          {CONFIG_BOUNDARIES.map((item) => (
            <div key={item.area} className="flex min-w-0 flex-col gap-1.5 border border-line bg-surface p-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h3 className="text-sm font-semibold text-foreground">{item.area}</h3>
                <Tag tone="neutral" wrap>
                  {item.managedBy}
                </Tag>
              </div>
              <p className="text-xs leading-5 text-muted">{item.detail}</p>
            </div>
          ))}
        </div>
        <div className="flex flex-wrap items-center gap-4 pt-2 text-xs text-muted">
          <Link href="/operator" className="rf-link">
            Operator Rehearsal Console →
          </Link>
          <Link href="/containment" className="rf-link">
            Sandbox Containment Proof →
          </Link>
        </div>
      </section>
    </main>
  );
}
