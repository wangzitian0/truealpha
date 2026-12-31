import Link from "next/link";
import { api } from "@/client/api";
import { formatCell, formatPercentFromFraction, formatRatio } from "@/client/format";
import { BacktestLimitations, backtestStatusStyle, runLimitations } from "@/components/backtest-basis";
import { BacktestTriggerButton } from "@/components/backtest-trigger-button";
import { IconChevronRight } from "@/components/icons";
import { MobileListShell } from "@/components/mobile-list-shell";
import { ReadStateNotice } from "@/components/read-state";
import { ResearchTable } from "@/components/research-table";
import { loadAuthed } from "../../_load";

export const dynamic = "force-dynamic";

export default async function BacktestListPage() {
  const { data, error, principal } = await loadAuthed("/research/backtest", (opts) => api.listBacktests(50, opts));
  const runs = data?.runs ?? [];

  return (
    <section aria-labelledby="backtest-list-heading" className="space-y-3 sm:space-y-5">
      <div className="flex items-center justify-between gap-2">
        <div className="min-w-0">
          <h1 id="backtest-list-heading" className="text-xl font-bold tracking-tight text-white sm:text-2xl">Backtests</h1>
          <p className="hidden text-xs text-muted-foreground sm:block">Quarter-end PIT strategy validation with explicit price basis and claim ceiling.</p>
        </div>
        {principal?.principalKind === "administrator" && <BacktestTriggerButton />}
      </div>
      {error && <ReadStateNotice state={{ kind: "error", message: error }} />}
      {runs.length === 0 && !error ? (
        <ReadStateNotice state={{ kind: "empty" }} overrides={{ empty: "No backtest runs found." }} />
      ) : (
        <>
          <div className="md:hidden">
            <MobileListShell placeholder="Filter strategy or universe…">
              {runs.map((r) => (
                <Link
                  key={r.run_id}
                  href={`/research/backtest/${encodeURIComponent(r.run_id)}`}
                  data-filter-text={`${r.strategy_key} ${r.universe_id} ${r.status}`}
                  className="block space-y-2.5 px-3.5 py-3 transition active:bg-card-elevated"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="flex min-w-0 items-baseline gap-1.5">
                        <span className="truncate text-sm font-bold text-white">{r.strategy_key}</span>
                        <span className="shrink-0 whitespace-nowrap font-mono text-[10px] text-muted-foreground">v{r.strategy_version}</span>
                      </div>
                      <div className="mt-0.5 truncate font-mono text-[11px] text-muted-foreground">
                        {r.universe_id.replace(/^universe:/, "")} · {r.start_date.slice(0, 4)}–{r.end_date.slice(0, 4)}
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      <span className={`rounded-full px-2 py-0.5 text-[10px] font-semibold ${backtestStatusStyle(r.status)}`}>
                        {r.status}
                      </span>
                      <IconChevronRight className="h-3.5 w-3.5 text-muted-foreground/70" />
                    </div>
                  </div>
                  <div className="grid grid-cols-4 gap-2 rounded-xl bg-background/50 px-2.5 py-2 text-center font-mono">
                    <div>
                      <div className="text-[9px] uppercase text-muted-foreground">CAGR</div>
                      <div className="text-xs font-bold text-emerald-300">{formatCell(formatPercentFromFraction(r.cagr_monthly))}</div>
                    </div>
                    <div>
                      <div className="text-[9px] uppercase text-muted-foreground">Bench</div>
                      <div className="text-xs font-semibold text-gray-200">{formatCell(formatPercentFromFraction(r.benchmark_cagr))}</div>
                    </div>
                    <div>
                      <div className="text-[9px] uppercase text-muted-foreground">Sharpe</div>
                      <div className="text-xs font-semibold text-white">{formatCell(formatRatio(r.sharpe_daily))}</div>
                    </div>
                    <div>
                      <div className="text-[9px] uppercase text-muted-foreground">Max DD</div>
                      <div className="text-xs font-semibold text-rose-300">{formatCell(formatPercentFromFraction(r.max_dd_daily))}</div>
                    </div>
                  </div>
                </Link>
              ))}
            </MobileListShell>
          </div>

          <div className="hidden md:block">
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
          </div>
        </>
      )}
    </section>
  );
}
