"use client";

import { useState } from "react";

export function CommandBlock({
  label,
  command,
  note,
  testId,
}: {
  label?: string;
  command: string;
  note?: string;
  testId?: string;
}) {
  const [copied, setCopied] = useState(false);

  async function copy() {
    try {
      await navigator.clipboard.writeText(command);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      setCopied(false);
    }
  }

  return (
    <div
      className="flex flex-col border border-line bg-surface"
      data-testid={testId}
    >
      <div className="flex items-center justify-between gap-2 border-b border-line px-3 py-1.5">
        <span className="font-mono text-[11px] uppercase tracking-[0.12em] text-faint">
          {label ?? "CLI command"}
        </span>
        <button
          type="button"
          onClick={() => void copy()}
          className="inline-flex min-h-8 items-center border border-line bg-background px-2.5 font-mono text-[11px] text-muted transition-colors hover:border-foreground/40 hover:text-foreground"
        >
          {copied ? "Copied" : "Copy"}
        </button>
      </div>
      <pre
        tabIndex={0}
        className="overflow-x-auto bg-background px-3.5 py-3 font-mono text-xs leading-6 text-foreground"
      >
        <code>{command}</code>
      </pre>
      {note ? (
        <p className="border-t border-line px-3 py-2 text-xs text-faint">{note}</p>
      ) : null}
    </div>
  );
}
