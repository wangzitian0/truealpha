import {
  formatNumberMagnitude,
  formatPercentFromFraction,
  formatRatio,
  formatTierLabel,
  formatUsdMagnitude,
} from "@/client/format";

/** Format a heterogeneous factor value according to its declarative `value_kind`. */
export function formatFactorValue(
  value: string | number | null | undefined,
  valueKind: string | null | undefined,
  nodeKey?: string | null,
): string {
  if (value === null || value === undefined || value === "") return "—";
  const raw = String(value);
  if (nodeKey === "tier") return formatTierLabel(raw);
  if (nodeKey === "valuation_basis") {
    if (raw === "price_to_gross_profit") return "P/GP";
    if (raw === "price_to_sales") return "P/S";
    return raw.replace(/_/g, " ");
  }
  switch (valueKind) {
    case "currency":
      return formatUsdMagnitude(raw) ?? raw;
    case "per_employee": {
      const f = formatUsdMagnitude(raw);
      return f ? `${f}/emp` : raw;
    }
    case "per_share": {
      const r = formatRatio(raw);
      return r ? `$${r}` : raw;
    }
    case "percentage": {
      const p = formatPercentFromFraction(raw);
      return p ?? raw;
    }
    case "ratio":
      return formatRatio(raw) ?? raw;
    case "count":
      return formatNumberMagnitude(raw) ?? raw;
    case "time_years": {
      const r = formatRatio(raw);
      return r ? `${r}y` : raw;
    }
    case "enum":
      return raw.replace(/_/g, " ");
    case "text":
      return raw;
    default:
      return formatNumberMagnitude(raw) ?? raw;
  }
}

export function formulaOpBadgeClass(op: string | null | undefined): string {
  switch (op) {
    case "÷":
      return "bg-sky-500/15 text-sky-300 ring-sky-500/30";
    case "−":
      return "bg-rose-500/15 text-rose-300 ring-rose-500/30";
    case "×":
      return "bg-violet-500/15 text-violet-300 ring-violet-500/30";
    case "+":
      return "bg-emerald-500/15 text-emerald-300 ring-emerald-500/30";
    case "branch":
    case "guard":
    case "tier-map":
      return "bg-amber-500/15 text-amber-300 ring-amber-500/30";
    default:
      return "bg-muted/80 text-muted-foreground ring-border/70";
  }
}
