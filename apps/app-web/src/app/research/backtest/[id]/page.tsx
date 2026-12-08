import Link from "next/link";
import { api } from "@/client/api";
import { decodeRouteParam, formatCell, formatPercentFromFraction, formatRatio, formatUsdMagnitude } from "@/client/format";
import { BacktestBasis, backtestStatusStyle, sharpeRiskFreeSubtitle, statisticalValidationSummary, totalDividendsReceived } from "@/components/backtest-basis";
import { BacktestChart } from "@/components/backtest-chart";
import { ResearchTable } from "@/components/research-table";
import { loadAuthed } from "../../../_load";
import { ReadStateNotice } from "@/components/read-state";

export const dynamic = "force-dynamic";

export default async function BacktestDetailPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const runId = decodeRouteParam(id);
  const { data: detail, error } = await loadAuthed("/research/backtest", (opts) => api.getBacktest(runId, opts), { notFoundOn404: true });
  if (!detail) return error ? <ReadStateNotice state={{ kind: "error", message: error }} /> : <p className="text-sm text-red-400">Failed to load backtest.</p>;
  const { run, valuations = [], trades = [] } = detail;
  const sharpeSub = sharpeRiskFreeSubtitle(run);
  const dividendsTotal = totalDividendsReceived(run);
  const stats = statisticalValidationSummary(run);
  const dsrNum = stats?.deflatedSharpe ? Number(stats.deflatedSharpe) : null;
  const lowDsrWarning = dsrNum !== null && Number.isFinite(dsrNum) && dsrNum < 0.5;

  return (
    <section aria-labelledby="backtest-detail-heading" className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <div className="flex items-center gap-2 text-xs text-gray-400">
            <Link href="/research/backtest" className="hover:text-white">Backtests</Link>
            <span>/</span>
            <span className="font-mono text-gray-300" title={run.run_id}>{run.run_id.slice(0, 20)}…</span>
          </div>
          <h1 id="backtest-detail-heading" className="mt-1 text-2xl font-bold tracking-tight text-white">{run.strategy_key} ({run.strategy_version})</h1>
          <p className="text-xs text-gray-400">Universe: <span className="font-mono text-gray-300">{run.universe_id}</span> • {run.start_date} to {run.end_date}</p>
        </div>
        <span className={`rounded-full px-3 py-1 text-xs font-semibold uppercase ${backtestStatusStyle(run.status)}`}>{run.status}</span>
      </div>
      <BacktestBasis run={run} />
      {run.error_message && (
        <div
          role="alert"
          data-testid="backtest-error-message"
          className="rounded-xl border border-red-500/40 bg-red-950/30 p-4 font-mono text-xs text-red-200"
        >
          {run.error_message}
        </div>
      )}
      <div className="grid grid-cols-2 gap-4 md:grid-cols-4">
        {[
          [
            "CAGR",
            formatCell(formatPercentFromFraction(run.cagr_monthly)),
            dividendsTotal
              ? `Benchmark ${formatCell(formatPercentFromFraction(run.benchmark_cagr))} • Div ${formatUsdMagnitude(dividendsTotal)}`
              : `Benchmark ${formatCell(formatPercentFromFraction(run.benchmark_cagr))}`,
            "text-emerald-400",
          ],
          ["Sharpe (daily)", formatCell(formatRatio(run.sharpe_daily)), sharpeSub, "text-white"],
          ["Max Drawdown", formatCell(formatPercentFromFraction(run.max_dd_daily)), `Benchmark ${formatCell(formatPercentFromFraction(run.benchmark_max_dd))}`, "text-rose-400"],
          ["Turnover", formatCell(formatRatio(run.turnover_monthly)), "Monthly", "text-gray-200"],
        ].map(([label, val, sub, cls]) => (
          <div key={label} className="rounded-xl border border-border bg-card p-4">
            <div className="text-xs text-gray-400">{label}</div>
            <div className={`mt-1 text-2xl font-bold font-mono ${cls}`}>{val}</div>
            <div className="text-[10px] text-gray-500">{sub}</div>
          </div>
        ))}
      </div>
      {stats && (
        <section
          aria-labelledby="statistical-validation-heading"
          data-testid="backtest-statistical-validation"
          className="rounded-xl border border-border bg-card p-5 space-y-4"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 id="statistical-validation-heading" className="text-sm font-semibold text-white">
                Statistical Validation &amp; Anti-Overfitting
              </h2>
              <p className="text-xs text-gray-400">
                Walk-Forward IS/OOS stability, seeded 95% bootstrap intervals, and Deflated Sharpe across {stats.trialCount} trial(s).
              </p>
            </div>
            {lowDsrWarning && (
              <span className="rounded-full border border-amber-500/30 bg-amber-500/10 px-2.5 py-0.5 text-[11px] font-medium text-amber-300">
                Overfitting Risk (DSR &lt; 0.50)
              </span>
            )}
          </div>
          <div className="grid grid-cols-2 gap-3 text-xs md:grid-cols-4">
            <div className="rounded-lg border border-border/60 bg-background/50 p-3">
              <div className="text-gray-400">Deflated Sharpe (DSR)</div>
              <div className="mt-1 font-mono text-base font-bold text-white">{formatCell(formatRatio(stats.deflatedSharpe))}</div>
              <div className="text-[10px] text-gray-500">
                PSR {formatCell(formatRatio(stats.probabilisticSharpe))} • Null max {formatCell(formatRatio(stats.expectedMaxNullSharpe))}
              </div>
            </div>
            <div className="rounded-lg border border-border/60 bg-background/50 p-3">
              <div className="text-gray-400">Excess t-stat / p-value</div>
              <div className="mt-1 font-mono text-base font-bold text-white">
                {formatCell(formatRatio(stats.tStat))} /{" "}
                {(() => {
                  const p = stats.pValue !== null && stats.pValue !== undefined ? Number(stats.pValue) : NaN;
                  if (!Number.isFinite(p)) return formatCell(null);
                  return p < 0.001 ? "<0.001" : p.toFixed(3);
                })()}
              </div>
              <div className="text-[10px] text-gray-500">{stats.observations} daily observations</div>
            </div>
            <div className="rounded-lg border border-border/60 bg-background/50 p-3">
              <div className="text-gray-400">Bootstrap 95% CI</div>
              <div className="mt-1 font-mono text-xs text-white">
                Sharpe [{formatCell(formatRatio(stats.sharpeCiLow))}, {formatCell(formatRatio(stats.sharpeCiHigh))}]
              </div>
              <div className="mt-0.5 font-mono text-[11px] text-gray-400">
                CAGR [{formatCell(formatPercentFromFraction(stats.cagrCiLow))}, {formatCell(formatPercentFromFraction(stats.cagrCiHigh))}]
              </div>
            </div>
            <div className="rounded-lg border border-border/60 bg-background/50 p-3">
              <div className="text-gray-400">Walk-Forward IS vs OOS</div>
              <div className="mt-1 font-mono text-xs text-white">
                CAGR {formatCell(formatPercentFromFraction(stats.isCagr))} → {formatCell(formatPercentFromFraction(stats.oosCagr))}
              </div>
              <div className="mt-0.5 font-mono text-[11px] text-gray-400">
                Sharpe {formatCell(formatRatio(stats.isSharpe))} → {formatCell(formatRatio(stats.oosSharpe))}
                {stats.oosSharpeRetention ? ` (${formatPercentFromFraction(stats.oosSharpeRetention)} ret.)` : ""}
              </div>
            </div>
          </div>
        </section>
      )}
      <BacktestChart valuationsMonthly={valuations.filter((v) => v.resolution === "1M")} valuationsDaily={valuations.filter((v) => v.resolution === "1D")} />
      {trades.length > 0 && (
        <ResearchTable caption="Backtest trades" headers={["Date", "Symbol", "Side", "Shares", "Price", "Value", "Weight after"]}>
          {trades.map((t) => (
            <tr key={t.trade_id} className="border-t border-border font-mono text-xs">
              <td className="px-3 py-2">{t.trade_date}</td>
              <td className="px-3 py-2 text-white">{t.symbol}</td>
              <td className="px-3 py-2">{t.side}</td>
              <td className="px-3 py-2">{formatRatio(t.shares)}</td>
              <td className="px-3 py-2">{formatRatio(t.execution_price)}</td>
              <td className="px-3 py-2">{formatUsdMagnitude(t.trade_value)}</td>
              <td className="px-3 py-2">{formatPercentFromFraction(t.weight_after)}</td>
            </tr>
          ))}
        </ResearchTable>
      )}
    </section>
  );
}
