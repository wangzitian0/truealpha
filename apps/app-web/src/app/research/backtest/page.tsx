import Link from "next/link";
import { api } from "@/client/api";
import { formatCell, formatPercentFromFraction, formatRatio } from "@/client/format";
import { BacktestLimitations, backtestStatusStyle, runLimitations } from "@/components/backtest-basis";
import { BacktestTriggerButton } from "@/components/backtest-trigger-button";
import { ReadStateNotice } from "@/components/read-state";
import { ResearchTable } from "@/components/research-table";
import { loadAuthed } from "../../_load";

export const dynamic = "force-dynamic";

export default async function BacktestListPage() {
  const { data, error, principal } = await loadAuthed("/research/backtest", (opts) => api.listBacktests(50, opts));
  const runs = data?.runs ?? [];

  return (
    <section aria-labelledby="backtest-list-heading" className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:flex-wrap sm:items-start sm:justify-between">
        <div className="min-w-0">
          <h1 id="backtest-list-heading" className="text-2xl font-bold tracking-tight text-white sm:text-3xl">Portfolio Backtests</h1>
          <p className="mt-1.5 text-sm text-muted-foreground">Quarter-end PIT backtests with explicit price basis and claim ceiling.</p>
        </div>
        {principal?.principalKind === "administrator" && <BacktestTriggerButton />}
      </div>
      {error && <ReadStateNotice state={{ kind: "error", message: error }} />}
      {runs.length === 0 && !error ? (
        <ReadStateNotice state={{ kind: "empty" }} overrides={{ empty: "No backtest runs found." }} />
      ) : (
        <ResearchTable
          caption="Portfolio backtests"
          headers={["Strategy", "Universe", "Time Horizon", "Basis", "CAGR", "Benchmark CAGR", "Sharpe", "Max DD", "Turnover", "Status", "Action"]}
          filterPlaceholder="Filter strategy or universe…"
        >
          {runs.map((r) => (
            <tr key={r.run_id} data-run-id={r.run_id} className="border-t border-border/70">
              <th scope="row" className="px-4 py-3 font-medium text-white">
                <div>{r.strategy_key}</div>
                <div className="text-xs font-normal text-muted-foreground">{r.strategy_version}</div>
              </th>
              <td className="px-4 py-3 font-mono text-xs text-muted-foreground">{r.universe_id}</td>
              <td className="px-4 py-3 text-xs text-muted-foreground whitespace-nowrap">{r.start_date} ~ {r.end_date}</td>
              <td className="px-4 py-3 font-mono text-xs text-muted-foreground">
                <div data-price-basis={r.price_basis ?? ""}>{r.price_basis ?? "not recorded"}</div>
                <div className="text-amber-300" data-claim-ceiling={r.claim_ceiling ?? ""}>{r.claim_ceiling ?? "not recorded"}</div>
                <details className="mt-1 font-sans text-muted-foreground"><summary className="cursor-pointer">Limitations ({runLimitations(r).length})</summary><BacktestLimitations run={r} /></details>
              </td>
              <td className="px-4 py-3 text-right font-mono font-semibold text-emerald-300">{formatCell(formatPercentFromFraction(r.cagr_monthly))}</td>
              <td className="px-4 py-3 text-right font-mono text-gray-300">{formatCell(formatPercentFromFraction(r.benchmark_cagr))}</td>
              <td className="px-4 py-3 text-right font-mono">{formatCell(formatRatio(r.sharpe_daily))}</td>
              <td className="px-4 py-3 text-right font-mono text-rose-300">{formatCell(formatPercentFromFraction(r.max_dd_daily))}</td>
              <td className="px-4 py-3 text-right font-mono text-muted-foreground">{formatCell(formatRatio(r.turnover_monthly))}</td>
              <td className="px-4 py-3 text-center"><span className={`inline-flex rounded-full px-2.5 py-0.5 text-xs font-medium ${backtestStatusStyle(r.status)}`}>{r.status}</span></td>
              <td className="px-4 py-3 text-right"><Link href={`/research/backtest/${encodeURIComponent(r.run_id)}`} className="inline-flex min-h-[36px] items-center rounded-lg px-2.5 text-xs font-semibold text-accent-hover hover:bg-accent/10 hover:underline sm:min-h-0">Inspect →</Link></td>
            </tr>
          ))}
        </ResearchTable>
      )}
    </section>
  );
}
