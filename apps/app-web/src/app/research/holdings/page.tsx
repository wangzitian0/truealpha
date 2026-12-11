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
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 id="holdings-heading" className="text-2xl font-bold tracking-tight">Fund holdings &amp; valuation</h1>
          <p className="mt-2 text-sm text-gray-400">SEC N-PORT weights joined to governed strategy valuation outputs.</p>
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
        <p className="text-sm text-gray-400">No holdings captured yet.</p>
      ) : (
        funds.map((fund) => (
          <div key={fund.fund_id} className="space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="space-y-1">
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                  <h2 className="text-lg font-semibold">{fund.fund_name}</h2>
                  {fund.availability_status && <AvailabilityBadge status={fund.availability_status} />}
                  <ConfidenceBadge confidence={fund.confidence} />
                  {fund.source_evidence_status && (
                    <span className="font-mono text-[11px] text-gray-400">{fund.source_evidence_status}</span>
                  )}
                </div>
                <span className="block text-xs text-gray-400">
                  period {fund.report_period} · filed weight {formatCell(formatRatio(fund.total_weight_pct))}% · resolved {formatCell(formatRatio(fund.resolved_weight_pct))}% · valued {formatCell(formatRatio(fund.valued_weight_pct))}%
                  {fund.weighted_gap ? ` · weighted gap (${valuationBasisLabel(fund.weighted_gap_basis)}) ${formatCell(formatRatio(fund.weighted_gap))}` : ""}
                  {fund.virtual_revenue ? ` · virtual rev ${formatUsdMagnitude(fund.virtual_revenue)}` : ""}
                  {fund.virtual_gross_profit ? ` · virtual GP ${formatUsdMagnitude(fund.virtual_gross_profit)}` : ""}
                  {fund.virtual_employees ? ` · virtual emp ${formatNumberMagnitude(fund.virtual_employees)}` : ""}
                  {fund.virtual_gppe ? ` · virtual GPPE ${formatUsdMagnitude(fund.virtual_gppe)}` : ""}
                </span>
                <ReasonCodesPills codes={fund.reason_codes} />
              </div>
              <CardExportButton kind="etf" issuerId={fund.fund_id} isAdmin={principal?.principalKind === "administrator"} />
            </div>
            <ResearchTable caption={`Holdings for ${fund.fund_name}`} headers={["Holding", "Ticker", "Weight", "P/S", "P/GP", "Target mid", "Gap", "GPPE tier"]}>
              {(fund.lines ?? []).map((line, index) => {
                const wt = formatRatio(line.weight_pct);
                const tgt = formatRatio(line.target_pgp_midpoint) ?? formatRatio(line.target_ps_midpoint);
                return (
                  <tr key={`${line.holding_name}-${index}`} className="border-t border-border">
                    <td className="px-3 py-1.5">{line.holding_name}</td>
                    <td className="px-3 py-1.5 font-mono text-xs text-gray-400">{formatCell(line.ticker)}</td>
                    <td className="px-3 py-1.5 tabular-nums">{formatCell(wt ? `${wt}%` : null)}</td>
                    <td className="px-3 py-1.5 tabular-nums">{formatCell(formatRatio(line.current_ps))}</td>
                    <td className="px-3 py-1.5 tabular-nums">{formatCell(formatRatio(line.current_pgp))}</td>
                    <td className="px-3 py-1.5 tabular-nums">{formatCell(tgt)}</td>
                    <td className="px-3 py-1.5 tabular-nums">{formatCell(formatRatio(line.valuation_gap))}</td>
                    <td className="px-3 py-1.5 text-xs">{formatCell(line.tier)}</td>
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
