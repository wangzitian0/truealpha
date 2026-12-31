import { api } from "@/client/api";
import { formatCell, formatNumberMagnitude, formatRatio, formatUsdMagnitude } from "@/client/format";
import { valuationBasisLabel } from "@/client/strategy";
import { CardExportButton } from "@/components/card-export-button";
import { HeadFreshnessBadge } from "@/components/head-freshness-badge";
import { gapPillClass } from "@/components/label-utils";
import { MobileListShell } from "@/components/mobile-list-shell";
import { AvailabilityBadge, ConfidenceBadge, ReadStateNotice, ReasonCodesPills } from "@/components/read-state";
import { ResearchTable } from "@/components/research-table";
import { loadAuthed } from "../../_load";

export const dynamic = "force-dynamic";

export default async function HoldingsPage() {
  const { data, error, principal } = await loadAuthed("/research/holdings", (opts) => api.getFunds(opts));
  const funds = data?.funds ?? [];

  return (
    <section aria-labelledby="holdings-heading" className="space-y-3 sm:space-y-5">
      <div className="flex flex-wrap items-center gap-2">
        <h1 id="holdings-heading" className="text-xl font-bold tracking-tight text-white sm:text-2xl">Holdings</h1>
        {data && (
          <HeadFreshnessBadge
            ageHours={data.head_age_hours}
            limitHours={data.head_limit_hours}
            freshness={data.head_freshness}
            cutoffAt={data.cutoff_at}
            governed={data.governed}
          />
        )}
      </div>

      {error && <ReadStateNotice state={{ kind: "error", message: error }} />}
      {funds.length === 0 && !error ? (
        <p className="rounded-2xl border border-border bg-card p-5 text-sm text-muted-foreground">No holdings captured yet.</p>
      ) : (
        funds.map((fund) => (
          <div key={fund.fund_id} className="space-y-3">
            <div className="space-y-3 rounded-2xl border border-border/80 bg-card/95 p-3.5 sm:p-4">
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <h2 className="text-base font-bold text-white sm:text-lg">{fund.fund_name}</h2>
                    {fund.availability_status && <AvailabilityBadge status={fund.availability_status} />}
                    <ConfidenceBadge confidence={fund.confidence} compact />
                  </div>
                  <p className="mt-0.5 font-mono text-[11px] text-muted-foreground">
                    Period {fund.report_period} · Filed {formatCell(formatRatio(fund.total_weight_pct))}% · Resolved {formatCell(formatRatio(fund.resolved_weight_pct))}%
                  </p>
                </div>
                <CardExportButton kind="etf" issuerId={fund.fund_id} isAdmin={principal?.principalKind === "administrator"} />
              </div>

              <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
                <div className="rounded-xl border border-border/60 bg-background/50 px-3 py-2">
                  <div className="text-[10px] font-medium uppercase tracking-wide text-muted-foreground">Valued Weight</div>
                  <div className="mt-0.5 font-mono text-sm font-bold text-white">{formatCell(formatRatio(fund.valued_weight_pct))}%</div>
                </div>
                <div className="rounded-xl border border-border/60 bg-background/50 px-3 py-2">
                  <div className="text-[10px] font-medium uppercase tracking-wide text-muted-foreground">
                    Weighted Gap ({valuationBasisLabel(fund.weighted_gap_basis)})
                  </div>
                  <div className="mt-0.5 font-mono text-sm font-bold text-emerald-300">{formatCell(formatRatio(fund.weighted_gap))}</div>
                </div>
                <div className="rounded-xl border border-border/60 bg-background/50 px-3 py-2">
                  <div className="text-[10px] font-medium uppercase tracking-wide text-muted-foreground">Virtual GPPE</div>
                  <div className="mt-0.5 font-mono text-sm font-bold text-white">{formatCell(formatUsdMagnitude(fund.virtual_gppe))}</div>
                </div>
                <div className="rounded-xl border border-border/60 bg-background/50 px-3 py-2">
                  <div className="text-[10px] font-medium uppercase tracking-wide text-muted-foreground">Virtual Rev / Emp</div>
                  <div className="mt-0.5 font-mono text-xs font-semibold text-gray-200">
                    {formatCell(formatUsdMagnitude(fund.virtual_revenue))} / {formatCell(formatNumberMagnitude(fund.virtual_employees))}
                  </div>
                </div>
              </div>
              <ReasonCodesPills codes={fund.reason_codes} />
            </div>

            <div className="md:hidden">
              <MobileListShell placeholder="Filter holding or ticker…">
                {(fund.lines ?? []).map((line, index) => {
                  const wt = formatRatio(line.weight_pct);
                  const tgt = formatRatio(line.target_pgp_midpoint) ?? formatRatio(line.target_ps_midpoint);
                  return (
                    <div
                      key={`${line.holding_name}-${index}`}
                      data-filter-text={`${line.ticker ?? ""} ${line.holding_name} ${line.tier ?? ""}`}
                      className="flex min-h-[64px] items-center justify-between gap-2.5 px-3.5 py-2.5"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-1.5">
                          <span className="font-mono text-sm font-bold text-white">{formatCell(line.ticker)}</span>
                          {line.tier && (
                            <span className="rounded bg-muted px-1.5 py-0.5 text-[9px] font-medium uppercase text-gray-300">
                              {line.tier}
                            </span>
                          )}
                        </div>
                        <div className="mt-0.5 truncate text-[11px] text-muted-foreground">{line.holding_name}</div>
                      </div>
                      <div className="shrink-0 text-right font-mono">
                        <div className="text-xs font-semibold text-gray-200 tabular-nums">{wt ? `${wt}%` : "—"} wt</div>
                        <div className="mt-0.5 text-[10px] text-muted-foreground tabular-nums">
                          {formatCell(formatRatio(line.current_pgp))}x → {formatCell(tgt)}x
                        </div>
                      </div>
                      <span className={`min-w-[54px] shrink-0 rounded-lg px-2 py-1 text-center font-mono text-xs font-bold tabular-nums ${gapPillClass(line.valuation_gap)}`}>
                        {formatCell(formatRatio(line.valuation_gap))}
                      </span>
                    </div>
                  );
                })}
              </MobileListShell>
            </div>

            <div className="hidden md:block">
              <ResearchTable
                caption={`Holdings for ${fund.fund_name}`}
                headers={["Holding", "Ticker", "Weight", "P/S", "P/GP", "Target mid", "Gap", "GPPE tier"]}
                filterPlaceholder="Filter holding or ticker…"
              >
                {(fund.lines ?? []).map((line, index) => {
                  const wt = formatRatio(line.weight_pct);
                  const tgt = formatRatio(line.target_pgp_midpoint) ?? formatRatio(line.target_ps_midpoint);
                  return (
                    <tr key={`${line.holding_name}-${index}`} className="border-t border-border/70">
                      <th scope="row" className="px-3 py-2 font-medium">{line.holding_name}</th>
                      <td className="px-3 py-2 font-mono text-xs text-muted-foreground">{formatCell(line.ticker)}</td>
                      <td className="px-3 py-2 tabular-nums">{formatCell(wt ? `${wt}%` : null)}</td>
                      <td className="px-3 py-2 tabular-nums">{formatCell(formatRatio(line.current_ps))}</td>
                      <td className="px-3 py-2 tabular-nums">{formatCell(formatRatio(line.current_pgp))}</td>
                      <td className="px-3 py-2 tabular-nums">{formatCell(tgt)}</td>
                      <td className="px-3 py-2 tabular-nums">{formatCell(formatRatio(line.valuation_gap))}</td>
                      <td className="px-3 py-2 text-xs">{formatCell(line.tier)}</td>
                    </tr>
                  );
                })}
              </ResearchTable>
            </div>
          </div>
        ))
      )}
    </section>
  );
}
