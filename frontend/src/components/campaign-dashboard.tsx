"use client";

import Link from "next/link";
import { useState } from "react";

import type { CampaignSummaryItem } from "@/lib/campaign-types";

import { CampaignConfigurator } from "./campaign-configurator";
import { ProportionBar } from "./metric-bar";
import { Tag } from "./ui";

type Tab = "overview" | "configure";

function integrityTone(status: string): "good" | "warn" | "bad" {
  if (status === "valid_and_signed") return "good";
  if (status === "valid_unsigned") return "warn";
  return "bad";
}

function lifecycleTone(status: string): "good" | "warn" | "bad" | "neutral" {
  if (status === "completed") return "good";
  if (status === "verification_failed" || status === "failed") return "bad";
  if (status === "interrupted" || status === "budget_exhausted") return "warn";
  return "neutral";
}

export function CampaignDashboard({
  campaigns,
  accessRole,
  initialTab = "overview",
}: {
  campaigns: CampaignSummaryItem[];
  accessRole: string;
  initialTab?: Tab;
}) {
  const [tab, setTab] = useState<Tab>(initialTab);
  const [query, setQuery] = useState("");
  const [visibilityFilter, setVisibilityFilter] = useState<"all" | "public_demo" | "private">("all");
  const [failuresOnly, setFailuresOnly] = useState(false);

  const filtered = campaigns.filter((c) => {
    if (visibilityFilter !== "all" && c.visibility !== visibilityFilter) return false;
    if (failuresOnly && c.unique_verified_failures === 0) return false;
    if (query.trim()) {
      const q = query.trim().toLowerCase();
      return (
        c.campaign_name.toLowerCase().includes(q) ||
        c.campaign_id.toLowerCase().includes(q) ||
        c.target_id.toLowerCase().includes(q) ||
        c.strategy.toLowerCase().includes(q)
      );
    }
    return true;
  });

  const totalExecuted = campaigns.reduce((s, c) => s + c.executed_scenarios, 0);
  const totalPlanned = campaigns.reduce((s, c) => s + c.planned_scenarios, 0);
  const totalDelivered = campaigns.reduce((s, c) => s + c.delivered_fault_rules, 0);
  const totalScheduled = campaigns.reduce((s, c) => s + c.scheduled_fault_rules, 0);
  const totalFailures = campaigns.reduce((s, c) => s + c.unique_verified_failures, 0);
  const signedCount = campaigns.filter((c) => c.verification_status === "valid_and_signed").length;
  const damagedCount = campaigns.filter(
    (c) =>
      c.verification_status !== "valid_and_signed" && c.verification_status !== "valid_unsigned",
  ).length;

  return (
    <div className="flex flex-col gap-6">
      {/* Mode switcher */}
      <div className="flex flex-wrap items-center justify-between gap-4 border-b border-line">
        <div role="tablist" aria-label="Campaign views" className="flex gap-6">
          <button
            type="button"
            role="tab"
            aria-selected={tab === "overview"}
            data-testid="campaigns-tab-overview"
            onClick={() => setTab("overview")}
            className={`inline-flex min-h-11 items-center border-b-2 text-sm transition-colors ${
              tab === "overview"
                ? "border-foreground font-medium text-foreground"
                : "border-transparent text-muted hover:text-foreground"
            }`}
          >
            Campaign dashboard ({campaigns.length})
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={tab === "configure"}
            data-testid="campaigns-tab-configure"
            onClick={() => setTab("configure")}
            className={`inline-flex min-h-11 items-center border-b-2 text-sm transition-colors ${
              tab === "configure"
                ? "border-foreground font-medium text-foreground"
                : "border-transparent text-muted hover:text-foreground"
            }`}
          >
            Configure campaign (CLI)
          </button>
        </div>
        <p className="pb-2 font-mono text-xs text-faint" data-testid="campaigns-access-role">
          access_role={accessRole} · {campaigns.length} campaign{campaigns.length === 1 ? "" : "s"}
        </p>
      </div>

      {tab === "configure" ? (
        <CampaignConfigurator />
      ) : (
        <>
          {/* Summary metrics — explicitly separating lifecycle, faults, verdicts, and integrity */}
          {campaigns.length > 0 ? (
            <section
              aria-label="Campaign totals"
              className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4"
            >
              <div className="flex flex-col gap-2 border border-line bg-surface p-4">
                <span className="rf-label">Scenarios executed</span>
                <p className="font-mono text-xl font-semibold tabular-nums text-foreground">
                  {totalExecuted}{" "}
                  <span className="text-sm font-normal text-faint">/ {totalPlanned} planned</span>
                </p>
                <ProportionBar
                  label="Execution progress"
                  value={totalExecuted}
                  max={totalPlanned}
                  tone="truth"
                />
              </div>

              <div className="flex flex-col gap-2 border border-line bg-surface p-4">
                <span className="rf-label">Fault rules delivered</span>
                <p className="font-mono text-xl font-semibold tabular-nums text-foreground">
                  {totalDelivered}{" "}
                  <span className="text-sm font-normal text-faint">/ {totalScheduled} scheduled</span>
                </p>
                <ProportionBar
                  label="Fault delivery"
                  value={totalDelivered}
                  max={totalScheduled}
                  tone="agent"
                />
              </div>

              <div className="flex flex-col gap-2 border border-line bg-surface p-4">
                <span className="rf-label">Unique verified failures</span>
                <p
                  className={`font-mono text-xl font-semibold tabular-nums ${
                    totalFailures > 0 ? "text-bad" : "text-good"
                  }`}
                >
                  {totalFailures}
                </p>
                <p className="text-xs text-faint">
                  No aggregate reliability score is computed; inspect each failure individually.
                </p>
              </div>

              <div className="flex flex-col gap-2 border border-line bg-surface p-4">
                <span className="rf-label">Evidence integrity</span>
                <p className="font-mono text-xl font-semibold tabular-nums text-foreground">
                  {signedCount}{" "}
                  <span className="text-sm font-normal text-faint">signed</span>
                </p>
                <p className="text-xs text-faint">
                  {damagedCount > 0
                    ? `${damagedCount} bundle${damagedCount === 1 ? "" : "s"} failed verification`
                    : "All loaded bundles passed structural verification"}
                </p>
              </div>
            </section>
          ) : null}

          {/* Filters */}
          {campaigns.length > 0 ? (
            <div className="flex flex-wrap items-center gap-3">
              <label className="sr-only" htmlFor="campaign-search">
                Filter campaigns
              </label>
              <input
                id="campaign-search"
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Filter by campaign name, ID, target, or strategy…"
                className="min-h-10 min-w-64 flex-1 border border-line bg-surface px-3 text-sm text-foreground placeholder:text-faint"
              />
              <select
                aria-label="Filter by visibility"
                value={visibilityFilter}
                onChange={(e) =>
                  setVisibilityFilter(e.target.value as "all" | "public_demo" | "private")
                }
                className="min-h-10 border border-line bg-surface px-3 text-xs text-foreground"
              >
                <option value="all">All visibility</option>
                <option value="public_demo">Public demo</option>
                <option value="private">Private</option>
              </select>
              <label className="inline-flex min-h-10 cursor-pointer items-center gap-2 border border-line bg-surface px-3 text-xs text-muted">
                <input
                  type="checkbox"
                  checked={failuresOnly}
                  onChange={(e) => setFailuresOnly(e.target.checked)}
                />
                <span>With verified failures</span>
              </label>
            </div>
          ) : null}

          {/* Campaign list or empty state */}
          {campaigns.length === 0 ? (
            <div
              className="flex flex-col gap-3 border border-line bg-surface p-6"
              data-testid="campaigns-empty"
            >
              <p className="text-sm font-medium text-foreground">
                No campaigns available for this access scope.
              </p>
              <p className="text-sm leading-6 text-muted">
                Only explicitly approved public demo campaigns are shown without credentials;
                private campaigns require operator or read-only consumer authorization.
              </p>
              <div className="flex flex-wrap gap-3 pt-1">
                <button
                  type="button"
                  onClick={() => setTab("configure")}
                  className="rf-cta rf-cta-quiet"
                >
                  Generate a campaign CLI command →
                </button>
                <Link
                  href="/settings"
                  className="inline-flex min-h-11 items-center px-3 text-sm text-muted hover:text-foreground"
                >
                  Sign in for private campaigns
                </Link>
              </div>
            </div>
          ) : filtered.length === 0 ? (
            <p className="border border-line bg-surface p-6 text-sm text-muted">
              No campaigns match the current filter.
            </p>
          ) : (
            <ol className="flex flex-col gap-3" data-testid="campaigns-list">
              {filtered.map((c) => {
                const damaged =
                  c.verification_status !== "valid_and_signed" &&
                  c.verification_status !== "valid_unsigned";
                return (
                  <li
                    key={c.campaign_id}
                    data-testid="campaign-row"
                    data-campaign-id={c.campaign_id}
                    className={`flex flex-col gap-4 border bg-surface p-5 transition-colors hover:border-foreground/40 ${
                      damaged ? "border-bad/50" : "border-line"
                    }`}
                  >
                    <div className="flex flex-wrap items-start justify-between gap-3">
                      <div className="flex flex-col gap-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <Link
                            href={`/campaigns/${encodeURIComponent(c.campaign_id)}`}
                            className="text-base font-semibold text-foreground underline-offset-4 hover:underline"
                          >
                            {c.campaign_name}
                          </Link>
                          <code className="font-mono text-xs text-faint">{c.campaign_id}</code>
                        </div>
                        <p className="font-mono text-xs text-muted">
                          target={c.target_id} ({c.target_kind}) · strategy={c.strategy} · oracle=
                          {c.oracle_kind} · authority={c.verification_authority}
                          {c.signer_key_id ? ` · signer=${c.signer_key_id}` : ""}
                        </p>
                      </div>

                      {/* Explicitly separated Lifecycle / Integrity / Reliability Verdict tags */}
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Tag tone="neutral">{c.visibility}</Tag>
                        <Tag tone={lifecycleTone(c.status)}>{c.status}</Tag>
                        <Tag tone={c.unique_verified_failures > 0 ? "bad" : "good"}>
                          {c.unique_verified_failures} failure
                          {c.unique_verified_failures === 1 ? "" : "s"}
                        </Tag>
                        <Tag tone={integrityTone(c.verification_status)}>
                          {c.verification_status}
                        </Tag>
                      </div>
                    </div>

                    {!damaged ? (
                      <div className="grid gap-4 border-t border-line pt-3 sm:grid-cols-2">
                        <ProportionBar
                          label="Scenarios executed"
                          value={c.executed_scenarios}
                          max={c.planned_scenarios}
                          tone="truth"
                        />
                        <ProportionBar
                          label="Fault rules delivered"
                          value={c.delivered_fault_rules}
                          max={c.scheduled_fault_rules}
                          tone="agent"
                        />
                      </div>
                    ) : (
                      <p className="border-t border-bad/30 pt-3 text-xs text-bad">
                        Structural or cryptographic verification failed ({c.verification_status}).
                        Open detail to inspect verification issues.
                      </p>
                    )}
                  </li>
                );
              })}
            </ol>
          )}
        </>
      )}
    </div>
  );
}
