"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { OperatorLogin } from "./operator-console";
import { Tag } from "./ui";

export function SettingsSessionPanel({
  signedIn,
  accessRole,
}: {
  signedIn: boolean;
  accessRole: string;
}) {
  const router = useRouter();
  const [signingOut, setSigningOut] = useState(false);

  async function signOut() {
    setSigningOut(true);
    await fetch("/api/operator/session", { method: "DELETE" });
    setSigningOut(false);
    router.refresh();
  }

  return (
    <section
      aria-labelledby="access-title"
      className="grid gap-6 border border-line bg-surface p-6 md:grid-cols-2"
      data-testid="settings-access-panel"
    >
      <div className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <span className="rf-label">Access &amp; session</span>
          <Tag tone={signedIn ? "good" : "neutral"} testId="settings-access-role">
            {accessRole}
          </Tag>
        </div>
        <h2 id="access-title" className="text-lg font-semibold text-foreground">
          {signedIn ? "Operator session active" : "Public read-only access"}
        </h2>
        <p className="text-sm leading-6 text-muted">
          {signedIn
            ? "You are signed in with a server-side HttpOnly session cookie. Private campaigns and the Operator Rehearsal Console are unlocked."
            : "Without credentials, Moody Blues exposes only explicitly approved public demo evidence. Sign in with an operator token to inspect private campaigns or run operator rehearsals."}
        </p>
        {signedIn ? (
          <div className="flex flex-wrap items-center gap-3 pt-1">
            <Link href="/operator" className="rf-cta">
              Open operator console <span aria-hidden>→</span>
            </Link>
            <button
              type="button"
              disabled={signingOut}
              onClick={() => void signOut()}
              className="rf-cta rf-cta-quiet disabled:opacity-50"
            >
              {signingOut ? "Signing out…" : "Sign out"}
            </button>
          </div>
        ) : null}
      </div>

      <div className="flex flex-col justify-center">
        {signedIn ? (
          <div className="flex flex-col gap-2 border border-line bg-background p-4 text-xs text-muted">
            <span className="rf-label">Session security guarantees</span>
            <ul className="list-disc space-y-1 pl-4">
              <li>Credentials are stored strictly in a server-side HttpOnly SameSite=Strict cookie.</li>
              <li>Tokens are never exposed to browser JavaScript or rendered into the DOM.</li>
              <li>Campaign endpoints remain read-only; no arbitrary code is accepted over HTTP.</li>
            </ul>
          </div>
        ) : (
          <OperatorLogin />
        )}
      </div>
    </section>
  );
}
