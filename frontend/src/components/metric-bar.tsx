export type BarSegment = {
  label: string;
  value: number;
  tone: "good" | "bad" | "warn" | "neutral" | "agent" | "truth";
};

const TONE_BG: Record<BarSegment["tone"], string> = {
  good: "bg-good",
  bad: "bg-bad",
  warn: "bg-warn",
  neutral: "bg-line",
  agent: "bg-agent",
  truth: "bg-truth",
};

const TONE_DOT: Record<BarSegment["tone"], string> = {
  good: "bg-good",
  bad: "bg-bad",
  warn: "bg-warn",
  neutral: "bg-faint",
  agent: "bg-agent",
  truth: "bg-truth",
};

export function ProportionBar({
  label,
  value,
  max,
  tone = "truth",
  detail,
}: {
  label: string;
  value: number;
  max: number;
  tone?: BarSegment["tone"];
  detail?: string;
}) {
  const pct = max > 0 ? Math.min(100, Math.round((value / max) * 100)) : 0;
  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex items-baseline justify-between gap-2 text-xs">
        <span className="text-muted">{label}</span>
        <span className="font-mono tabular-nums text-foreground">
          {value}/{max} {detail ? <span className="text-faint">({detail})</span> : <span className="text-faint">({pct}%)</span>}
        </span>
      </div>
      <div
        role="img"
        aria-label={`${label}: ${value} of ${max} (${pct}%)`}
        className="h-1.5 w-full overflow-hidden bg-raised"
      >
        <div
          className={`h-full transition-all duration-150 ${TONE_BG[tone]}`}
          style={{ width: `${pct}%` }}
        />
      </div>
    </div>
  );
}

export function SegmentedBar({
  ariaLabel,
  segments,
}: {
  ariaLabel: string;
  segments: BarSegment[];
}) {
  const total = segments.reduce((sum, s) => sum + s.value, 0);
  return (
    <div className="flex flex-col gap-2">
      <div
        role="img"
        aria-label={ariaLabel}
        className="flex h-2 w-full overflow-hidden bg-raised"
      >
        {total === 0 ? (
          <div className="h-full w-full bg-line/40" />
        ) : (
          segments
            .filter((s) => s.value > 0)
            .map((s) => (
              <div
                key={s.label}
                className={`h-full ${TONE_BG[s.tone]}`}
                style={{ width: `${(s.value / total) * 100}%` }}
                title={`${s.label}: ${s.value}`}
              />
            ))
        )}
      </div>
      <ul className="flex flex-wrap gap-x-4 gap-y-1 font-mono text-[11px] text-muted">
        {segments.map((s) => (
          <li key={s.label} className="inline-flex items-center gap-1.5 tabular-nums">
            <span aria-hidden className={`inline-block h-2 w-2 ${TONE_DOT[s.tone]}`} />
            <span>{s.label}:</span>
            <span className="text-foreground">{s.value}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}
