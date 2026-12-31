import Link from "next/link";
import { api } from "@/client/api";
import { decodeRouteParam, formatCell, formatPercentFromFraction, formatRatio, formatUsdMagnitude } from "@/client/format";
import { BacktestBasis, backtestStatusStyle, sharpeRiskFreeSubtitle, statisticalValidationSummary, totalDividendsReceived } from "@/components/backtest-basis";
import { BacktestChart } from "@/components/backtest-chart";
import { IconArrowLeft } from "@/components/icons";
import { InPageTabs, type InPageTabItem } from "@/components/in-page-tabs";
import { ReadStateNotice } from "@/components/read-state";
import { ResearchTable } from "@/components/research-table";
import { loadAuthed } from "../../../_load";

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

  const tabs: InPageTabItem[] = [
    {
      id: "validation",
      label: "Basis & Stats",
      content: (
        <div className="space-y-4">
          <BacktestBasis run={run} />
          {stats && (
            <section
              aria-labelledby="statistical-validation-heading"
              data-testid="backtest-statistical-validation"
              className="space-y-3 rounded-2xl border border-border/80 bg-card/90 p-4"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h2 id="statistical-validation-heading" className="text-sm font-semibold text-white">
                    Statistical Validation &amp; Anti-Overfitting
                  </h2>
                  <p className="text-xs text-muted-foreground">
                    Walk-Forward IS/OOS stability, 95% bootstrap CI, and Deflated Sharpe ({stats.trialCount} trial(s)).
                  </p>
                </div>
                {lowDsrWarning && (
                  <span className="rounded-full border border-amber-500/30 bg-amber-500/10 px-2.5 py-0.5 text-[11px] font-medium text-amber-300">
                    Overfitting Risk (DSR &lt; 0.50)
                  </span>
                )}
              </div>
              <div className="grid grid-cols-2 gap-2.5 text-xs md:grid-cols-4">
                <div className="min-w-0 rounded-xl border border-border/60 bg-background/50 p-3">
                  <div className="text-muted-foreground">Deflated Sharpe (DSR)</div>
                  <div className="mt-1 font-mono text-base font-bold text-white">{formatCell(formatRatio(stats.deflatedSharpe))}</div>
                  <div className="text-[10px] text-muted-foreground">
                    PSR {formatCell(formatRatio(stats.probabilisticSharpe))} · Null {formatCell(formatRatio(stats.expectedMaxNullSharpe))}
                  </div>
                </div>
                <div className="min-w-0 rounded-xl border border-border/60 bg-background/50 p-3">
                  <div className="text-muted-foreground">t-stat / p-value</div>
                  <div className="mt-1 font-mono text-base font-bold text-white">
                    {formatCell(formatRatio(stats.tStat))} /{" "}
                    {(() => {
                      const p = stats.pValue !== null && stats.pValue !== undefined ? Number(stats.pValue) : NaN;
                      if (!Number.isFinite(p)) return formatCell(null);
                      return p < 0.001 ? "<0.001" : p.toFixed(3);
                    })()}
                  </div>
                  <div className="text-[10px] text-muted-foreground">{stats.observations} daily obs</div>
                </div>
                <div className="min-w-0 rounded-xl border border-border/60 bg-background/50 p-3">
                  <div className="text-muted-foreground">Bootstrap 95% CI</div>
                  <div className="mt-1 font-mono text-xs text-white">
                    SR [{formatCell(formatRatio(stats.sharpeCiLow))}, {formatCell(formatRatio(stats.sharpeCiHigh))}]
                  </div>
                  <div className="mt-0.5 font-mono text-[11px] text-muted-foreground">
                    CAGR [{formatCell(formatPercentFromFraction(stats.cagrCiLow))}, {formatCell(formatPercentFromFraction(stats.cagrCiHigh))}]
                  </div>
                </div>
                <div className="min-w-0 rounded-xl border border-border/60 bg-background/50 p-3">
                  <div className="text-muted-foreground">Walk-Forward IS → OOS</div>
                  <div className="mt-1 font-mono text-xs text-white">
                    {formatCell(formatPercentFromFraction(stats.isCagr))} → {formatCell(formatPercentFromFraction(stats.oosCagr))}
                  </div>
                  <div className="mt-0.5 font-mono text-[11px] text-muted-foreground">
                    SR {formatCell(formatRatio(stats.isSharpe))} → {formatCell(formatRatio(stats.oosSharpe))}
                  </div>
                </div>
              </div>
            </section>
          )}
        </div>
      ),
    },
    {
      id: "trades",
      label: "Trades",
      count: trades.length || undefined,
      content: trades.length === 0 ? (
        <p className="rounded-2xl border border-border/80 bg-card/90 p-5 text-sm text-muted-foreground">No trades recorded for this run.</p>
      ) : (
        <>
          <div className="divide-y divide-border/60 overflow-hidden rounded-2xl border border-border/80 bg-card/95 md:hidden">
            {trades.map((t) => (
              <div key={t.trade_id} className="flex items-center justify-between gap-2 px-3.5 py-2.5 font-mono text-xs">
                <div>
                  <div className="flex items-center gap-1.5">
                    <span className="font-bold text-white">{t.symbol}</span>
                    <span className={`rounded px-1.5 py-0.5 text-[10px] uppercase ${t.side === "buy" ? "bg-emerald-500/15 text-emerald-300" : "bg-rose-500/15 text-rose-300"}`}>
                      {t.side}
                    </span>
                  </div>
                  <div className="mt-0.5 text-[10px] text-muted-foreground">{t.trade_date} · {formatRatio(t.shares)} sh @ {formatRatio(t.execution_price)}</div>
                </div>
                <div className="text-right">
                  <div className="font-semibold text-gray-200">{formatUsdMagnitude(t.trade_value)}</div>
                  <div className="text-[10px] text-muted-foreground">Wt {formatPercentFromFraction(t.weight_after)}</div>
                </div>
              </div>
            ))}
          </div>
          <div className="hidden md:block">
            <ResearchTable caption="Backtest trades" headers={["Date", "Symbol", "Side", "Shares", "Price", "Value", "Weight after"]} filterPlaceholder="Filter trade symbol or side…">
              {trades.map((t) => (
                <tr key={t.trade_id} className="border-t border-border/70 font-mono text-xs">
                  <td className="px-3 py-2">{t.trade_date}</td>
                  <th scope="row" className="px-3 py-2 font-semibold text-white">{t.symbol}</th>
                  <td className="px-3 py-2">{t.side}</td>
                  <td className="px-3 py-2">{formatRatio(t.shares)}</td>
                  <td className="px-3 py-2">{formatRatio(t.execution_price)}</td>
                  <td className="px-3 py-2">{formatUsdMagnitude(t.trade_value)}</td>
                  <td className="px-3 py-2">{formatPercentFromFraction(t.weight_after)}</td>
                </tr>
              ))}
            </ResearchTable>
          </div>
        </>
      ),
    },
  ];

  return (
    <section aria-labelledby="backtest-detail-heading" className="space-y-3 sm:space-y-5">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0 space-y-1.5">
          <div className="flex items-center gap-2">
            <Link href="/research/backtest" className="inline-flex min-h-[34px] items-center gap-1 rounded-full border border-border bg-card-elevated/80 px-2.5 py-1 text-xs font-medium text-gray-200 hover:border-accent hover:text-white sm:min-h-0">
              <IconArrowLeft className="h-3.5 w-3.5" />
              <span>Backtests</span>
            </Link>
            <span className={`rounded-full px-2.5 py-0.5 text-[10px] font-semibold uppercase ${backtestStatusStyle(run.status)}`}>{run.status}</span>
          </div>
          <h1 id="backtest-detail-heading" className="text-xl font-bold tracking-tight text-white sm:text-2xl">
            {run.strategy_key} <span className="font-mono text-sm font-normal text-muted-foreground">v{run.strategy_version}</span>
          </h1>
          <p className="truncate font-mono text-[11px] text-muted-foreground">
            {run.universe_id.replace(/^universe:/, "")} · {run.start_date} ~ {run.end_date}
            <span className="sr-only" data-evidence="true">{run.run_id}</span>
          </p>
        </div>
      </div>

      {run.error_message && (
        <div
          role="alert"
          data-testid="backtest-error-message"
          className="rounded-2xl border border-red-500/40 bg-red-950/30 p-3.5 font-mono text-xs text-red-200"
        >
          {run.error_message}
        </div>
      )}

      <div className="grid grid-cols-2 gap-2.5 md:grid-cols-4 sm:gap-3">
        {[
          [
            "CAGR",
            formatCell(formatPercentFromFraction(run.cagr_monthly)),
            dividendsTotal
              ? `Bench ${formatCell(formatPercentFromFraction(run.benchmark_cagr))} · Div ${formatUsdMagnitude(dividendsTotal)}`
              : `Bench ${formatCell(formatPercentFromFraction(run.benchmark_cagr))}`,
            "text-emerald-300",
          ],
          ["Sharpe (daily)", formatCell(formatRatio(run.sharpe_daily)), sharpeSub, "text-white"],
          ["Max Drawdown", formatCell(formatPercentFromFraction(run.max_dd_daily)), `Bench ${formatCell(formatPercentFromFraction(run.benchmark_max_dd))}`, "text-rose-300"],
          ["Turnover", formatCell(formatRatio(run.turnover_monthly)), "Monthly", "text-gray-200"],
        ].map(([label, val, sub, cls]) => (
          <div key={label} className="min-w-0 rounded-2xl border border-border/80 bg-card/90 p-3 sm:p-4">
            <div className="text-[10px] font-medium uppercase tracking-wide text-muted-foreground">{label}</div>
            <div className={`mt-1 font-mono text-lg font-bold sm:text-2xl ${cls}`}>{val}</div>
            <div className="mt-0.5 truncate text-[10px] text-muted-foreground">{sub}</div>
          </div>
        ))}
      </div>

      <BacktestChart valuationsMonthly={valuations.filter((v) => v.resolution === "1M")} valuationsDaily={valuations.filter((v) => v.resolution === "1D")} />

      <InPageTabs tabs={tabs} defaultTab="validation" ariaLabel="Backtest detail sections" />
    </section>
  );
}
