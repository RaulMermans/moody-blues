import type { Metadata } from "next";

import { OnboardingWizard } from "@/components/onboarding-wizard";
import { Tag } from "@/components/ui";

export const metadata: Metadata = {
  title: "Connections",
  description:
    "Connect an AI agent, Python SDK target, MCP server, synthetic world, or offline replay environment to Moody Blues.",
};

export default function ConnectionsPage() {
  return (
    <main className="mx-auto flex w-full max-w-6xl flex-1 flex-col gap-10 px-4 pb-16 pt-8 sm:px-6">
      <header className="flex flex-col gap-3 border-b border-line pb-8">
        <div className="flex flex-wrap items-center gap-2">
          <span className="rf-label">Developer onboarding</span>
          <Tag tone="neutral">Framework-neutral</Tag>
          <Tag tone="truth">CLI &amp; SDK workflow</Tag>
        </div>
        <h1 className="rf-page-title">Connect your agent to Moody Blues</h1>
        <p className="rf-lead">
          Choose how your agent interacts with tools. Moody Blues stays application-independent:
          connecting an external agent never requires modifying Moody Blues&apos; core engine.
        </p>
      </header>

      <OnboardingWizard />
    </main>
  );
}
