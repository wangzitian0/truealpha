import { api } from "@/client/api";
import { formatCell, formatNumberMagnitude, formatRatio, formatUsdMagnitude } from "@/client/format";
import { valuationBasisLabel } from "@/client/strategy";
import { CardExportButton } from "@/components/card-export-button";
import { HeadFreshnessBadge } from "@/components/head-freshness-badge";
import { AvailabilityBadge, ConfidenceBadge, ReadStateNotice, ReasonCodesPills } from "@/components/read-state";
import { ResearchTable } from "@/components/research-table";
import { loadAuthed } from "../../_load";

export const dynamic = "force-dynamic";

export default async function HoldingsPage() {
  const { data, error, principal } = await loadAuthed("/research/holdings", (opts) => api.getFunds(opts));
  const funds = data?.funds ?? [];

  return (
    <section aria-labelledby="holdings-heading" className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:flex-wrap sm:items-start sm:justify-between">
        <div className="min-w-0">
          <h1 id="holdings-heading" className="text-2xl font-bold tracking-tight text-white sm:text-3xl">Fund holdings &amp; valuation</h1>
          <p className="mt-1.5 text-sm text-muted-foreground">SEC N-PORT weights joined to governed strategy valuation outputs.</p>
        </div>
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
          <div key={fund.fund_id} className="space-y-4">
            <div className="flex flex-col gap-4 rounded-2xl border border-border/80 bg-card/90 p-4 sm:flex-row sm:flex-wrap sm:items-start sm:justify-between sm:p-5">
              <div className="min-w-0 flex-1 space-y-2">
                <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1.5">
                  <h2 className="text-lg font-semibold text-white">{fund.fund_name}</h2>
                  {fund.availability_status && <AvailabilityBadge status={fund.availability_status} />}
                  <ConfidenceBadge confidence={fund.confidence} />
                  {fund.source_evidence_status && (
                    <span className="font-mono text-[11px] text-muted-foreground">{fund.source_evidence_status}</span>
                  )}
                </div>
                <div className="flex flex-wrap gap-1.5 font-mono text-[11px] text-gray-300">
                  <span className="rounded-lg border border-border/70 bg-background/60 px-2.5 py-1">period {fund.report_period}</span>
                  <span className="rounded-lg border border-border/70 bg-background/60 px-2.5 py-1">filed {formatCell(formatRatio(fund.total_weight_pct))}%</span>
                  <span className="rounded-lg border border-border/70 bg-background/60 px-2.5 py-1">resolved {formatCell(formatRatio(fund.resolved_weight_pct))}%</span>
                  <span className="rounded-lg border border-border/70 bg-background/60 px-2.5 py-1">valued {formatCell(formatRatio(fund.valued_weight_pct))}%</span>
                  {fund.weighted_gap && (
                    <span className="rounded-lg border border-border/70 bg-background/60 px-2.5 py-1">
                      weighted gap ({valuationBasisLabel(fund.weighted_gap_basis)}) {formatCell(formatRatio(fund.weighted_gap))}
                    </span>
                  )}
                  {fund.virtual_revenue && (
                    <span className="rounded-lg border border-border/70 bg-background/60 px-2.5 py-1">virtual rev {formatUsdMagnitude(fund.virtual_revenue)}</span>
                  )}
                  {fund.virtual_gross_profit && (
                    <span className="rounded-lg border border-border/70 bg-background/60 px-2.5 py-1">virtual GP {formatUsdMagnitude(fund.virtual_gross_profit)}</span>
                  )}
                  {fund.virtual_employees && (
                    <span className="rounded-lg border border-border/70 bg-background/60 px-2.5 py-1">virtual emp {formatNumberMagnitude(fund.virtual_employees)}</span>
                  )}
                  {fund.virtual_gppe && (
                    <span className="rounded-lg border border-border/70 bg-background/60 px-2.5 py-1">virtual GPPE {formatUsdMagnitude(fund.virtual_gppe)}</span>
                  )}
                </div>
                <ReasonCodesPills codes={fund.reason_codes} />
              </div>
              <CardExportButton kind="etf" issuerId={fund.fund_id} isAdmin={principal?.principalKind === "administrator"} />
            </div>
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
        ))
      )}
    </section>
  );
}
