import { formatRatio } from "@/client/format";
import {
  NOTICE_STYLE,
  readStateMessage,
  type ReadState,
  type ReadStateOverrides,
} from "@/client/read-state";
import { confidenceBand, type ConfidenceBand } from "@/contracts/confidenceBands.generated";
export type { ReadState };

type Availability = "available" | "unavailable" | "stale" | "excluded" | "low_confidence" | "error" | string;

const CONFIDENCE_BAND_STYLE: Record<ConfidenceBand, string> = {
  high: "border-emerald-500/40 text-emerald-300",
  medium: "border-amber-500/40 text-amber-300",
  low: "border-red-500/40 text-red-300",
};

export function ConfidenceBadge({
  confidence,
  compact = false,
}: {
  confidence: string | number | null | undefined;
  compact?: boolean;
}) {
  const num =
    confidence === null || confidence === undefined || confidence === ""
      ? NaN
      : Number(confidence);
  const band = confidenceBand(num);
  if (band === null) {
    return <span className="font-mono text-xs text-gray-500">—</span>;
  }
  const formatted = formatRatio(num) ?? String(confidence);
  return (
    <span
      data-confidence-band={band}
      title={`confidence ${formatted} (${band})`}
      className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 font-mono text-xs font-medium tabular-nums ${CONFIDENCE_BAND_STYLE[band]}`}
    >
      <span>{formatted}</span>
      {!compact && <span className="text-[10px] uppercase opacity-80">{band}</span>}
    </span>
  );
}

export function ReasonCodesPills({ codes }: { codes: readonly string[] | null | undefined }) {
  const list = (codes ?? []).filter((c) => Boolean(c && c.trim()));
  if (list.length === 0) return null;
  return (
    <div className="mt-1 flex flex-wrap gap-1" data-testid="reason-codes">
      {list.map((code) => (
        <span
          key={code}
          className="rounded border border-border bg-slate-900 px-1.5 py-0.5 font-mono text-[10px] text-gray-400"
        >
          {code}
        </span>
      ))}
    </div>
  );
}

const AVAILABILITY_STYLE: Record<string, string> = {
  available: "border-emerald-500/40 text-emerald-300",
  unavailable: "border-gray-600 text-gray-400",
  stale: "border-amber-500/40 text-amber-300",
  excluded: "border-gray-600 text-gray-400",
  low_confidence: "border-amber-500/40 text-amber-300",
  not_applicable: "border-gray-600 text-gray-400",
  error: "border-red-500/40 text-red-300",
};

export function AvailabilityBadge({ status }: { status: Availability }) {
  return (
    <span
      className={`inline-block rounded-full border px-2 py-0.5 text-xs font-medium ${AVAILABILITY_STYLE[status] ?? AVAILABILITY_STYLE.unavailable}`}
    >
      {status}
    </span>
  );
}

/** Renders the notice for a non-ready state (`ready` and `stale` render data). */
export function ReadStateNotice({
  state,
  overrides,
}: {
  state: ReadState<unknown>;
  overrides?: ReadStateOverrides;
}) {
  if (state.kind === "ready" || state.kind === "stale") return null;
  const message = readStateMessage(state, overrides);
  if (message === null) return null;

  return (
    <p role="status" data-read-state={state.kind} className={`mt-4 rounded-lg border border-border bg-card p-4 ${NOTICE_STYLE[state.kind]}`}>
      {message}
    </p>
  );
}
