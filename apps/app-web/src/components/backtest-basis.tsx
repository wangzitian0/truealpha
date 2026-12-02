/**
 * #758: what a backtest run can claim. The price basis, the claim ceiling, the strategy
 * definition and the benchmark come from mart.backtest_runs as written; this component only
 * formats them. A run written before #758 has no basis, and the panel says so.
 */

import type { BacktestRun as BacktestRunRecord } from "@/client/api";
import { formatCell, formatPercentFromFraction } from "@/client/format";

const PRICE_BASIS_LABELS: Record<string, string> = {
  unadjusted_open_explicit_splits:
    "Unadjusted prices. Orders fill at the next session open. Splits apply once to held shares.",
};

const CLAIM_CEILING_LABELS: Record<string, string> = {
  price_return_no_dividends: "Price return only. Dividends are not included.",
  total_return_explicit_splits_and_cash_dividends:
    "Total return with explicit stock splits and split-unadjusted cash dividends credited on ex-date.",
};

const BENCHMARK_LABELS: Record<string, string> = {
  equal_weight_buy_and_hold_first_cutoff_issuers:
    "Equal weight over the issuers with inputs at the first cutoff. Each is bought at the first fill session open. A symbol without an open on that session is bought at its next open. Then all are held, on the same prices and costs.",
};

export function describe(labels: Record<string, string>, value: string | null | undefined): string {
  if (!value) return "Not recorded for this run.";
  return labels[value] ?? value;
}

export function backtestStatusStyle(status: string): string {
  if (status === "succeeded") return "bg-emerald-500/10 text-emerald-400 border border-emerald-500/20";
  if (status === "failed") return "bg-rose-500/10 text-rose-400 border border-rose-500/20";
  return "bg-amber-500/10 text-amber-400 border border-amber-500/20";
}

/** The limitations the nightly lane stored with the run (#758). A run before #758 has none. */
export function runLimitations(run: BacktestRunRecord): string[] {
  const stored = (run.metrics_payload ?? {})["limitations"];
  return Array.isArray(stored) ? stored.map((item) => String(item)) : [];
}

export function BacktestLimitations({ run }: { run: BacktestRunRecord }) {
  const limitations = runLimitations(run);
  return (
    <ul className="list-disc space-y-1 pl-4" data-backtest-limitations={limitations.length}>
      {limitations.length === 0 ? (
        <li>No limitations were recorded for this run.</li>
      ) : (
        limitations.map((item) => <li key={item}>{item}</li>)
      )}
    </ul>
  );
}

/** Benchmark symbols that no open ever bought, so their weight stayed cash (#758). */
export function benchmarkNeverFilled(run: BacktestRunRecord): string[] {
  const benchmark = (run.metrics_payload ?? {})["benchmark"];
  const stored =
    benchmark !== null && typeof benchmark === "object"
      ? (benchmark as Record<string, unknown>)["never_filled"]
      : undefined;
  return Array.isArray(stored) ? stored.map((item) => String(item)) : [];
}

/** Dynamic Sharpe risk-free subtitle from `metrics_payload.sharpe_risk_free`. */
export function sharpeRiskFreeSubtitle(run: BacktestRunRecord): string {
  const rfObj = (run.metrics_payload ?? {})["sharpe_risk_free"];
  if (rfObj !== null && typeof rfObj === "object") {
    const rec = rfObj as Record<string, unknown>;
    const rawVal = rec["value"];
    const seriesId = rec["series_id"];
    const num = typeof rawVal === "string" || typeof rawVal === "number" ? Number(rawVal) : Number.NaN;
    if (Number.isFinite(num) && num > 0) {
      const pct = `${(num * 100).toFixed(2)}%`;
      return seriesId ? `PIT 3M Treasury ${pct} (${String(seriesId)})` : `PIT Treasury ${pct}`;
    }
  }
  return "Risk-adjusted (rf=0)";
}

/** Total cash dividends received string if recorded in `metrics_payload`. */
export function totalDividendsReceived(run: BacktestRunRecord): string | null {
  const raw = (run.metrics_payload ?? {})["total_dividends_received"];
  if (typeof raw !== "string" && typeof raw !== "number") return null;
  const num = Number(raw);
  return Number.isFinite(num) && num > 0 ? String(raw) : null;
}

export interface BacktestStatisticalValidationView {
  observations: number;
  tStat: string | null;
  pValue: string | null;
  isCagr: string | null;
  oosCagr: string | null;
  isSharpe: string | null;
  oosSharpe: string | null;
  isMaxDrawdown: string | null;
  oosMaxDrawdown: string | null;
  oosSharpeRetention: string | null;
  sharpeCiLow: string | null;
  sharpeCiHigh: string | null;
  cagrCiLow: string | null;
  cagrCiHigh: string | null;
  probabilisticSharpe: string | null;
  deflatedSharpe: string | null;
  expectedMaxNullSharpe: string | null;
  trialCount: number;
}

function asStr(val: unknown): string | null {
  return typeof val === "string" || typeof val === "number" ? String(val) : null;
}

/** Parse persisted `metrics_payload.statistical_validation` safely for display. */
export function statisticalValidationSummary(run: BacktestRunRecord): BacktestStatisticalValidationView | null {
  const raw = (run.metrics_payload ?? {})["statistical_validation"];
  if (raw === null || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  const wf = obj["walk_forward"] && typeof obj["walk_forward"] === "object" ? (obj["walk_forward"] as Record<string, unknown>) : null;
  const ci = obj["bootstrap_95_ci"] && typeof obj["bootstrap_95_ci"] === "object" ? (obj["bootstrap_95_ci"] as Record<string, unknown>) : null;
  const dsr = obj["deflated_sharpe"] && typeof obj["deflated_sharpe"] === "object" ? (obj["deflated_sharpe"] as Record<string, unknown>) : null;
  return {
    observations: typeof obj["observations"] === "number" ? obj["observations"] : 0,
    tStat: asStr(obj["t_stat"]),
    pValue: asStr(obj["p_value"]),
    isCagr: wf ? asStr(wf["is_cagr"]) : null,
    oosCagr: wf ? asStr(wf["oos_cagr"]) : null,
    isSharpe: wf ? asStr(wf["is_sharpe"]) : null,
    oosSharpe: wf ? asStr(wf["oos_sharpe"]) : null,
    isMaxDrawdown: wf ? asStr(wf["is_max_drawdown"]) : null,
    oosMaxDrawdown: wf ? asStr(wf["oos_max_drawdown"]) : null,
    oosSharpeRetention: wf ? asStr(wf["oos_sharpe_retention"]) : null,
    sharpeCiLow: ci ? asStr(ci["sharpe_ci_low"]) : null,
    sharpeCiHigh: ci ? asStr(ci["sharpe_ci_high"]) : null,
    cagrCiLow: ci ? asStr(ci["cagr_ci_low"]) : null,
    cagrCiHigh: ci ? asStr(ci["cagr_ci_high"]) : null,
    probabilisticSharpe: dsr ? asStr(dsr["probabilistic_sharpe"]) : null,
    deflatedSharpe: dsr ? asStr(dsr["deflated_sharpe"]) : null,
    expectedMaxNullSharpe: dsr ? asStr(dsr["expected_max_null_sharpe"]) : null,
    trialCount: dsr && typeof dsr["trial_count"] === "number" ? dsr["trial_count"] : 1,
  };
}

export function BacktestBasis({ run }: { run: BacktestRunRecord }) {
  return (
    <div className="rounded-xl border border-amber-500/30 bg-amber-500/5 p-4 text-xs text-gray-300" data-backtest-basis>
      <dl className="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div>
          <dt className="font-semibold uppercase tracking-wider text-gray-400">Price basis</dt>
          <dd data-price-basis={run.price_basis ?? ""}>
            {describe(PRICE_BASIS_LABELS, run.price_basis)}
            {run.price_basis && <span className="ml-1 font-mono text-gray-500">({run.price_basis})</span>}
          </dd>
        </div>
        <div>
          <dt className="font-semibold uppercase tracking-wider text-gray-400">Claim ceiling</dt>
          <dd data-claim-ceiling={run.claim_ceiling ?? ""}>
            {describe(CLAIM_CEILING_LABELS, run.claim_ceiling)}
            {run.claim_ceiling && <span className="ml-1 font-mono text-gray-500">({run.claim_ceiling})</span>}
          </dd>
        </div>
        <div>
          <dt className="font-semibold uppercase tracking-wider text-gray-400">Benchmark</dt>
          <dd data-benchmark-rule={run.benchmark_rule ?? ""}>
            {describe(BENCHMARK_LABELS, run.benchmark_rule)} CAGR {formatCell(formatPercentFromFraction(run.benchmark_cagr))}, max drawdown{" "}
            {formatCell(formatPercentFromFraction(run.benchmark_max_dd))}.
            {benchmarkNeverFilled(run).length > 0 && (
              <span className="mt-1 block text-amber-400" data-benchmark-never-filled={benchmarkNeverFilled(run).join(",")}>
                Never bought, so held as cash for the whole run: {benchmarkNeverFilled(run).join(", ")}.
              </span>
            )}
          </dd>
        </div>
        <div>
          <dt className="font-semibold uppercase tracking-wider text-gray-400">Strategy definition</dt>
          <dd className="font-mono text-gray-400" data-definition-sha256={run.definition_content_sha256 ?? ""}>
            {run.definition_content_sha256 ?? "Not recorded for this run."}
          </dd>
        </div>
      </dl>
      <div className="mt-3">
        <div className="font-semibold uppercase tracking-wider text-gray-400">Limitations</div>
        <BacktestLimitations run={run} />
      </div>
    </div>
  );
}
