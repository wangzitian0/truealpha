import { formatRatio } from "@/client/format";

export interface HeadFreshnessProps {
  ageHours?: number | null;
  limitHours?: number | null;
  freshness?: string | null;
  cutoffAt?: string | null;
  governed?: boolean;
}

function toneFor(freshness: string | null | undefined): { pill: string; dot: string } {
  if (freshness === "fresh") {
    return {
      pill: "border-emerald-500/35 bg-emerald-500/8 text-emerald-300",
      dot: "bg-emerald-400",
    };
  }
  if (freshness === "stale" || freshness === "withheld") {
    return {
      pill: "border-amber-500/35 bg-amber-500/8 text-amber-300",
      dot: "bg-amber-400",
    };
  }
  return {
    pill: "border-border text-gray-300",
    dot: "bg-gray-500",
  };
}

export function HeadFreshnessBadge({ ageHours, limitHours, freshness, cutoffAt, governed }: HeadFreshnessProps) {
  if (!cutoffAt && ageHours == null && !freshness) return null;
  const ageText = ageHours != null ? formatRatio(ageHours) : null;
  const limitText = limitHours != null ? formatRatio(limitHours) : null;
  const datePart = cutoffAt ? `as of ${cutoffAt.slice(0, 10)}` : "served head";
  const scopePart = governed === true ? "governed" : governed === false ? "latest" : null;
  const meterPart =
    ageText && limitText
      ? `${ageText}h / ${limitText}h`
      : ageText
        ? `${ageText}h`
        : null;
  const statusPart = freshness || "untracked";
  const summary = [datePart, scopePart, meterPart, statusPart].filter(Boolean).join(" · ");
  const compact = [
    statusPart,
    ageText ? `${ageText}h` : null,
    cutoffAt ? cutoffAt.slice(5, 10) : null,
  ]
    .filter(Boolean)
    .join(" · ");
  const tone = toneFor(freshness);

  return (
    <span
      data-served-run-age={ageHours != null ? String(Math.floor(ageHours)) : ""}
      data-head-freshness={statusPart}
      title={summary}
      className={`inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full border px-2.5 py-0.5 font-mono text-[11px] leading-tight sm:px-3 sm:py-1 sm:text-xs ${tone.pill}`}
    >
      <span aria-hidden="true" className={`h-1.5 w-1.5 shrink-0 rounded-full ${tone.dot}`} />
      <span className="sm:hidden">{compact}</span>
      <span className="hidden sm:inline">{summary}</span>
    </span>
  );
}
