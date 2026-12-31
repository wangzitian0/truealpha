import { confidenceBand, type ConfidenceBand } from "@/contracts/confidenceBands.generated";
import type { PegGrowthConvention } from "@/client/strategy";

/** Split "AAPL · Apple Inc." into clean ticker + company name for compact mobile rows. */
export function splitIssuerLabel(label: string | null | undefined): { ticker: string; company: string } {
  const raw = (label ?? "").trim();
  if (!raw) return { ticker: "—", company: "" };
  const idx = raw.indexOf(" · ");
  if (idx === -1) return { ticker: raw, company: "" };
  return {
    ticker: raw.slice(0, idx).trim(),
    company: raw.slice(idx + 3).trim(),
  };
}

export const CONF_DOT_CLASS: Record<ConfidenceBand, string> = {
  high: "bg-emerald-400",
  medium: "bg-amber-400",
  low: "bg-rose-400",
};

export function confidenceDotClass(confidence: string | number | null | undefined): { band: ConfidenceBand | null; className: string } {
  const num = confidence === null || confidence === undefined || confidence === "" ? NaN : Number(confidence);
  const band = confidenceBand(num);
  if (band === null) return { band: null, className: "bg-gray-600" };
  return { band, className: CONF_DOT_CLASS[band] };
}

export function gapPillClass(value: string | number | null | undefined): string {
  const num = value === null || value === undefined || value === "" ? NaN : Number(value);
  if (!Number.isFinite(num)) return "bg-muted/80 text-muted-foreground";
  if (num > 0) return "bg-emerald-500/15 text-emerald-300 ring-1 ring-inset ring-emerald-500/30";
  if (num < 0) return "bg-rose-500/15 text-rose-300 ring-1 ring-inset ring-rose-500/30";
  return "bg-muted/80 text-gray-200";
}

export function formatSignedPercent(value: string | number | null | undefined): string {
  const num = value === null || value === undefined || value === "" ? NaN : Number(value);
  if (!Number.isFinite(num)) return "—";
  const pct = num * 100;
  const sign = pct > 0 ? "+" : "";
  return `${sign}${pct.toFixed(1)}%`;
}

export function shortPegConvention(convention: PegGrowthConvention): string {
  switch (convention) {
    case "historical_cagr":
      return "Hist CAGR";
    case "geometric_cagr":
      return "3Y CAGR";
    case "consensus":
      return "Consensus";
    case "guidance":
      return "Guidance";
  }
}

export function compactReasonLabel(codes: readonly string[] | null | undefined): string {
  if (!codes || codes.length === 0) return "—";
  const first = codes[0] ?? "";
  if (first === "non_positive_growth") return "Neg growth";
  if (first === "insufficient_earnings_history" || first === "insufficient_3y_window") return "No 3Y base";
  if (first === "negative_base_period") return "Neg base";
  return first.replace(/_/g, " ");
}
