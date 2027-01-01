import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { CommandBlock } from "@/components/command-block";
import { LoadingPanel, Tag } from "@/components/ui";
import { getContainment, listCampaigns, listInvestigations } from "@/lib/evidence";

export const metadata: Metadata = {
  title: "Evidence",
  description:
    "Cryptographic integrity, offline verification, trust boundaries, and sandbox containment proof.",
};

const TRUST_LAYERS = [
  {
    title: "1. Agent claims",
    tone: "agent" as const,
    body: "Untrusted self-reports emitted by the agent at the end of a run. A claim of 'completed' is never treated as proof of correctness.",
  },
  {
    title: "2. Observed protocol behaviour",
    tone: "neutral" as const,
    body: "Tool calls, arguments, injected faults, and delivered responses captured at the MCP proxy or gateway boundary (Protocol Oracle).",
  },
  {
    title: "3. Verified committed state",
    tone: "truth" as const,
    body: "Authoritative rows read directly from the world store by the Truth Oracle after the agent stops — independent of what tools returned.",
  },
  {
    title: "4. Cryptographic integrity",
    tone: "good" as const,
    body: "SHA-256 digests over mb-jcs-v2 (RFC 8785-aligned) canonical bytes and optional Ed25519 manifest signatures detect tampering or truncation.",
  },
  {
    title: "5. Producer attribution",
    tone: "warn" as const,
    body: "Identifies which key signed a bundle. A valid signature proves integrity and origin — it does NOT establish that the producer's assertions are true.",
  },
] as const;

async function EvidenceInventory() {
  const [investigations, campaigns, containment] = await Promise.all([
    listInvestigations(),
    listCampaigns(),
    getContainment(),
  ]);

  const invItems = investigations.ok ? investigations.data.items : [];
  const verifiedInv = invItems.filter((i) => i.integrity === "verified").length;
  const corruptInv = invItems.length - verifiedInv;
  const cmpItems = campaigns.ok ? campaigns.data.campaigns : [];

  return (
    <div className="flex flex-col gap-8">
      {/* Live Integrity Snapshot */}
      <section aria-labelledby="integrity-inventory-title" className="grid gap-4 md:grid-cols-3">
        <h2 id="integrity-inventory-title" className="sr-only">
          Live integrity inventory
        </h2>

        <div className="flex flex-col gap-2 border border-line bg-surface p-5">
          <span className="rf-label">Recorded investigations</span>
          <p className="font-mono text-2xl font-semibold tabular-nums text-foreground">
            {verifiedInv} / {invItems.length}{" "}
            <span className="text-xs font-normal text-faint">hash-verified</span>
          </p>
          <p className="text-xs text-muted">
            {corruptInv > 0
              ? `${corruptInv} bundle${corruptInv === 1 ? "" : "s"} refused for integrity mismatch`
              : "All loaded bundles match manifest SHA-256 digests"}
          </p>
        </div>

        <div className="flex flex-col gap-2 border border-line bg-surface p-5">
          <span className="rf-label">Campaign bundles</span>
          <p className="font-mono text-2xl font-semibold tabular-nums text-foreground">
            {cmpItems.length}{" "}
            <span className="text-xs font-normal text-faint">accessible</span>
          </p>
          <div className="flex flex-wrap gap-1.5 pt-1">
            <Tag tone="good">
              {cmpItems.filter((c) => c.verification_status === "valid_and_signed").length} signed
            </Tag>
            <Tag tone="warn">
              {cmpItems.filter((c) => c.verification_status === "valid_unsigned").length} unsigned
            </Tag>
            <Tag tone="bad">
              {
                cmpItems.filter(
                  (c) =>
                    c.verification_status !== "valid_and_signed" &&
                    c.verification_status !== "valid_unsigned",
                ).length
              }{" "}
              failed
            </Tag>
          </div>
        </div>

        <div className="flex flex-col justify-between gap-2 border border-line bg-surface p-5">
          <span className="rf-label">Sandbox containment</span>
          {containment.ok ? (
            <>
              <div className="flex items-center gap-2">
                <Tag tone={containment.data.status === "PASS" ? "good" : "bad"}>
                  {containment.data.status}
                </Tag>
                <span className="font-mono text-xs text-muted">
                  {containment.data.attempts.filter((a) => a.held).length}/
                  {containment.data.attempts.length} escape attempts blocked
                </span>
              </div>
              <Link href="/containment" className="rf-link text-xs">
                Inspect full containment report →
              </Link>
            </>
          ) : (
            <p className="text-xs text-muted">No containment report recorded on this host yet.</p>
          )}
        </div>
      </section>

      {/* Campaign verification table */}
      {cmpItems.length > 0 ? (
        <section aria-labelledby="campaign-integrity-list" className="flex flex-col gap-3">
          <h2 id="campaign-integrity-list" className="rf-section-title">
            Campaign bundle verification status
          </h2>
          <ul className="divide-y divide-line border-y border-line">
            {cmpItems.map((c) => (
              <li
                key={c.campaign_id}
                className="flex flex-wrap items-center justify-between gap-3 py-4"
              >
                <div className="flex flex-col gap-0.5">
                  <Link
                    href={`/campaigns/${encodeURIComponent(c.campaign_id)}`}
                    className="text-sm font-medium text-foreground underline-offset-4 hover:underline"
                  >
                    {c.campaign_name}
                  </Link>
                  <span className="font-mono text-xs text-faint">
                    {c.campaign_id} · authority={c.verification_authority}
                    {c.signer_key_id ? ` · key=${c.signer_key_id}` : " · unsigned"}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <Tag tone="neutral">{c.visibility}</Tag>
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
              </li>
            ))}
          </ul>
        </section>
      ) : null}
    </div>
  );
}

export default function EvidencePage() {
  return (
    <main className="mx-auto flex w-full max-w-6xl flex-1 flex-col gap-10 px-4 pb-16 pt-8 sm:px-6">
      <header className="flex flex-col gap-3 border-b border-line pb-6">
        <div className="flex flex-wrap items-center gap-2">
          <span className="rf-label">Integrity &amp; verification</span>
          <Tag tone="good">mb-jcs-v2 · Ed25519</Tag>
          <Tag tone="neutral">17 frozen JSON Schemas</Tag>
        </div>
        <h1 className="rf-page-title">Evidence &amp; Cryptographic Integrity</h1>
        <p className="rf-lead">
          Moody Blues separates what an agent claimed, what the protocol observed, what actually
          committed, and whether the evidence file was tampered with.
        </p>
      </header>

      {/* Critical truthfulness callout */}
      <section
        aria-label="Verification boundaries"
        className="grid gap-4 border border-line bg-surface p-5 md:grid-cols-2"
      >
        <div className="flex flex-col gap-1 border-l-2 border-warn pl-3.5">
          <h2 className="text-sm font-semibold text-foreground">
            Signatures prove integrity, not truth
          </h2>
          <p className="text-sm leading-6 text-muted">
            A valid Ed25519 signature establishes that a bundle has not been altered since signing
            by the named producer key. It does not establish that the producer&apos;s assertions are
            true.
          </p>
        </div>
        <div className="flex flex-col gap-1 border-l-2 border-bad pl-3.5">
          <h2 className="text-sm font-semibold text-foreground">
            Inconclusive is never a pass
          </h2>
          <p className="text-sm leading-6 text-muted">
            When an injected fault never fired or the record cannot settle whether an invariant
            held, Moody Blues marks the outcome INCONCLUSIVE — never a successful reliability test.
          </p>
        </div>
      </section>

      {/* 5 Trust Layers */}
      <section aria-labelledby="trust-layers-title" className="flex flex-col gap-4">
        <h2 id="trust-layers-title" className="rf-section-title">
          Five distinct layers of evidence
        </h2>
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
          {TRUST_LAYERS.map((layer) => (
            <div key={layer.title} className="flex min-w-0 flex-col gap-2 border border-line bg-surface p-4">
              <Tag tone={layer.tone} wrap>
                {layer.title}
              </Tag>
              <p className="text-xs leading-5 text-muted">{layer.body}</p>
            </div>
          ))}
        </div>
      </section>

      {/* Live Inventory */}
      <Suspense fallback={<LoadingPanel label="Checking evidence integrity across bundles" />}>
        <EvidenceInventory />
      </Suspense>

      {/* Offline verification CLI */}
      <section aria-labelledby="offline-verify-title" className="flex flex-col gap-3">
        <h2 id="offline-verify-title" className="rf-section-title">
          Verify evidence offline
        </h2>
        <CommandBlock
          label="Offline verification commands (zero network required)"
          command={`# Verify a signed or unsigned campaign bundle\nuv run moody-blues campaign-verify --target <path/to/manifest.json> --keyring <trusted-keyring.json>\n\n# Verify all committed recorded investigations\nuv run moody-blues recorded-verify\n\n# Export the 17 frozen public JSON Schemas\nuv run moody-blues contracts-export --out-dir ./docs/contracts`}
          note="Raw MCP cassettes contain unredacted payloads and are strictly refused by export, push, and HTTP APIs."
        />
      </section>
    </main>
  );
}
