export interface ClaimCeilingProps {
  claimCeiling?: string | null;
  reviewState?: string | null;
  definitionVersion?: string | null;
}

export function ClaimCeilingBanner({ claimCeiling, reviewState, definitionVersion }: ClaimCeilingProps) {
  const ceiling = (claimCeiling || "preview").trim();
  const details = [definitionVersion ? `definition ${definitionVersion}` : null, reviewState ? `review: ${reviewState}` : null]
    .filter(Boolean)
    .join(" · ");

  return (
    <details
      role="note"
      data-claim-ceiling={ceiling}
      data-review-state={reviewState ?? "unknown"}
      className="group min-w-0 rounded-lg border border-amber-400/30 bg-amber-400/8 px-2.5 py-1 text-[11px] text-amber-300"
    >
      <summary className="flex cursor-pointer list-none items-center justify-between gap-2 select-none">
        <span className="truncate">
          <strong className="font-semibold uppercase tracking-wide">{ceiling}</strong>
          {definitionVersion ? ` v${definitionVersion}` : ""} · Not investment advice
        </span>
        <span className="shrink-0 font-mono text-[10px] text-amber-300/80 group-open:hidden">Details ▾</span>
        <span className="hidden shrink-0 font-mono text-[10px] text-amber-300/80 group-open:inline">Hide ▴</span>
      </summary>
      <p className="mt-1.5 border-t border-amber-400/20 pt-1.5 text-[11px] leading-relaxed text-amber-200/90">
        Screened candidates from a versioned strategy definition with no realized-PnL evidence (claim ceiling:{" "}
        <code>{ceiling}</code>
        {details ? ` · ${details}` : ""}). Not investment advice.
      </p>
    </details>
  );
}
