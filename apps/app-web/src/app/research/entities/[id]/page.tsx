import Link from "next/link";
import { api } from "@/client/api";
import { decodeRouteParam, formatCell, formatNumberMagnitude, formatPercentFromFraction, formatRatio, formatSignedRatio, formatTierLabel, formatUsdMagnitude, signColor } from "@/client/format";
import { PEG_CONVENTION_LABELS, PEG_GROWTH_CONVENTIONS, type PegGrowthConvention, valuationBasisLabel } from "@/client/strategy";
import { CardExportButton } from "@/components/card-export-button";
import { StatBox } from "@/components/entity-stat-card";
import { HeadFreshnessBadge } from "@/components/head-freshness-badge";
import { AvailabilityBadge, ConfidenceBadge, ReadStateNotice, ReasonCodesPills } from "@/components/read-state";
import { ResearchTable } from "@/components/research-table";
import { TraceInputsTable } from "@/components/trace-inputs-table";
import { loadAuthed } from "../../../_load";

export const dynamic = "force-dynamic";

export default async function EntityDetailPage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams?: Promise<{ convention?: string }>;
}) {
  const [{ id }, sp] = await Promise.all([params, searchParams ?? Promise.resolve<{ convention?: string }>({})]);
  const convention: PegGrowthConvention =
    sp.convention === "consensus" || sp.convention === "guidance" || sp.convention === "geometric_cagr"
      ? sp.convention
      : "historical_cagr";
  const issuerId = decodeRouteParam(id);
  const { data: detail, error, principal } = await loadAuthed(`/research/entities/${encodeURIComponent(issuerId)}`, (opts) =>
    api.getEntity(issuerId, opts, convention),
  );
  const supplyExposure = detail?.supply_chain_exposure ?? null;
  const analystRatings = detail?.analyst_ratings ?? null;
  const rows = detail?.decisions ?? [];
  const latest = rows[0];
  const basisLabel = valuationBasisLabel(latest?.valuation_basis);

  const td = "px-4 py-3";
  const pill = "rounded-md border px-2.5 py-0.5 text-xs";
  return (
    <section aria-labelledby="entity-heading" className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <div className="flex flex-wrap items-center gap-3">
            <h1 id="entity-heading" className="text-2xl font-bold tracking-tight text-white md:text-3xl">{detail?.label ?? issuerId}</h1>
            <span className={`${pill} border-border bg-card font-mono text-gray-400`} data-evidence={detail?.issuer_id ?? issuerId}>{detail?.issuer_id ?? issuerId}</span>
            {latest?.tier && <span className={`${pill} border-sky-800 bg-sky-950/60 font-semibold text-sky-400`}>{formatTierLabel(latest.tier)}</span>}
          </div>
          <div className="mt-2 flex gap-2 text-xs">
            {PEG_GROWTH_CONVENTIONS.map((c) => <Link key={c} href={`/research/entities/${encodeURIComponent(issuerId)}?convention=${c}`} className={`rounded px-2 py-0.5 border ${c === convention ? "border-sky-500 text-sky-300" : "border-border text-gray-400"}`}>{PEG_CONVENTION_LABELS[c]}</Link>)}
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          {detail && (
            <HeadFreshnessBadge
              ageHours={detail.head_age_hours}
              limitHours={detail.head_limit_hours}
              freshness={detail.head_freshness}
              cutoffAt={detail.cutoff_at}
              governed={detail.governed}
            />
          )}
          <CardExportButton
            issuerId={detail?.issuer_id ?? issuerId}
            cutoff={latest?.cutoff_at}
            convention={convention}
            isAdmin={principal?.principalKind === "administrator"}
          />
        </div>
      </div>
      {error && <ReadStateNotice state={{ kind: "error", message: error }} />}
      {detail && (
        <>
          {detail.basic_info && (
            <div className="rounded-xl border border-border bg-card p-4" data-testid="entity-basic-info">
              <div className="mb-2 text-xs font-semibold uppercase tracking-wide text-gray-400">Stock Basic Profile &amp; Confidence</div>
              <div className="grid gap-3 text-xs md:grid-cols-4">
                <div>
                  <div className="text-gray-400">Ticker / Exchange</div>
                  <div className="font-mono text-white">
                    {formatCell(detail.basic_info.primary_ticker)} · {formatCell(detail.basic_info.primary_exchange)}
                  </div>
                </div>
                <div>
                  <div className="text-gray-400">CIK / SIC Sector</div>
                  <div className="font-mono text-white">
                    {formatCell(detail.basic_info.cik)} · {formatCell(detail.basic_info.sector_gics_or_sic)}
                  </div>
                </div>
                <div>
                  <div className="text-gray-400">Market Cap (Conf)</div>
                  <div className="flex flex-wrap items-center gap-2 font-mono text-white">
                    <span>{formatCell(formatUsdMagnitude(detail.basic_info.market_cap))}</span>
                    <ConfidenceBadge confidence={detail.basic_info.market_cap_confidence} />
                  </div>
                </div>
                <div>
                  <div className="text-gray-400">Close · Shares · FYE</div>
                  <div className="font-mono text-white">
                    {formatCell(formatRatio(detail.basic_info.close_price))} · {formatCell(formatNumberMagnitude(detail.basic_info.shares_outstanding))} · {formatCell(detail.basic_info.fiscal_year_end)}
                  </div>
                </div>
              </div>
            </div>
          )}
          <div className="grid gap-3 md:grid-cols-4">
            <StatBox label="Labor efficiency" value={formatCell(formatUsdMagnitude(latest?.capital_adjusted_labor_efficiency))} />
            <StatBox label={`Current ${basisLabel}`} value={formatCell(formatRatio(latest?.current_multiple))} />
            <StatBox label={`Gap (${basisLabel})`} value={formatCell(formatSignedRatio(latest?.valuation_gap))} />
            <StatBox
              label={`PEG (${PEG_CONVENTION_LABELS[convention]})`}
              value={
                latest?.peg != null
                  ? formatCell(formatRatio(latest.peg))
                  : (latest?.peg_reason_codes?.length ?? 0) > 0
                    ? latest!.peg_reason_codes!.join(", ")
                    : convention === "historical_cagr"
                      ? formatCell(null)
                      : "unsourced"
              }
            />
          </div>
          {rows.length > 0 && (
            <ResearchTable caption="Strategy decisions" headers={["Cutoff", "Rank", "Tier", `Current ${basisLabel}`, `Target ${basisLabel}`, "Gap", "Weight", "Availability", "Trace"]}>
              {rows.map((r, i) => (
                <tr key={`${r.trace_id ?? i}-${r.cutoff_at}`} className="border-t border-border">
                  <td className={`${td} font-mono text-xs`}>{r.cutoff_at}</td>
                  <td className={`${td} font-mono`}>{formatCell(r.rank)}</td>
                  <td className={td}>{formatCell(formatTierLabel(r.tier))}</td>
                  <td className={`${td} tabular-nums`}>{formatCell(formatRatio(r.current_multiple))}</td>
                  <td className={`${td} tabular-nums`}>{formatCell(formatRatio(r.target_multiple))}</td>
                  <td className={`${td} tabular-nums ${signColor(r.valuation_gap)}`}>{formatCell(formatSignedRatio(r.valuation_gap))}</td>
                  <td className={`${td} tabular-nums`}>{formatCell(formatPercentFromFraction(r.target_weight))}</td>
                  <td className={td}>
                    <AvailabilityBadge status={r.availability ?? "unavailable"} />
                    {r.source_evidence_status && (
                      <div className="mt-1 font-mono text-[10px] text-gray-500">
                        {r.source_evidence_status}
                      </div>
                    )}
                  </td>
                  <td className={td}><Link href={`/research/trace?issuer_id=${encodeURIComponent(r.issuer_id)}&cutoff=${encodeURIComponent(r.cutoff_at)}`} className="text-accent hover:underline text-xs">trace →</Link></td>
                </tr>
              ))}
            </ResearchTable>
          )}
          {(detail.themes?.length ?? 0) > 0 && (
            <div className="space-y-2" data-testid="entity-themes-section">
              <h2 className="text-base font-semibold">Theme purity</h2>
              <ResearchTable caption="Entity themes" headers={["Theme", "Share", "In-theme rev", "Consolidated rev", "Segments", "Confidence", "Status"]}>
                {(detail.themes ?? []).map((t) => (
                  <tr key={String(t.theme_id ?? t.theme ?? "")} className="border-t border-border font-mono text-xs">
                    <td className={`${td} font-sans font-medium`}>{formatCell(t.theme as string | null | undefined)}</td>
                    <td className={td}>{formatCell(formatPercentFromFraction(t.theme_share as string | number | null | undefined))}</td>
                    <td className={td}>{formatCell(formatUsdMagnitude(t.in_theme_revenue as string | number | null | undefined))}</td>
                    <td className={td}>{formatCell(formatUsdMagnitude(t.consolidated_revenue as string | number | null | undefined))}</td>
                    <td className={td}>{formatCell(t.segments as number | string | null | undefined)}</td>
                    <td className={td}><ConfidenceBadge confidence={t.confidence as string | number | null | undefined} /></td>
                    <td className={td}>
                      <AvailabilityBadge status={String(t.availability_status ?? "unavailable")} />
                      {typeof t.source_evidence_status === "string" && t.source_evidence_status && (
                        <div className="mt-1 font-mono text-[10px] text-gray-500">
                          {t.source_evidence_status}
                        </div>
                      )}
                      <ReasonCodesPills codes={Array.isArray(t.reason_codes) ? (t.reason_codes as string[]) : undefined} />
                    </td>
                  </tr>
                ))}
              </ResearchTable>
            </div>
          )}
          {(detail.node_values?.length ?? 0) > 0 && <div className="rounded-xl border border-border bg-card p-5"><h2 className="text-base font-semibold">Metric forest nodes</h2><TraceInputsTable nodeValues={detail.node_values ?? []} mode="nodes" /></div>}
          {analystRatings && (() => {
            const analysts = analystRatings.analysts ?? [];
            const hasInstitution = analysts.some((a) => Boolean(a.institution));
            return (
              <div className="space-y-3 rounded-xl border border-border bg-card p-5" data-testid="entity-analyst-section">
                <div className="flex flex-wrap items-baseline justify-between gap-2">
                  <h2 className="text-base font-semibold text-white">Analyst Consensus &amp; Matured Track Record</h2>
                  <span className="font-mono text-xs text-gray-400">
                    Rating {formatCell(analystRatings.consensus_rating)} · Target{" "}
                    {formatCell(formatRatio(analystRatings.target_price))} · Track Record{" "}
                    {formatCell(formatRatio(analystRatings.track_record_score))} · Analysts{" "}
                    {String(analystRatings.analysts_count ?? 0)} (Buy {String(analystRatings.buy_count ?? 0)} / Hold{" "}
                    {String(analystRatings.hold_count ?? 0)} / Sell {String(analystRatings.sell_count ?? 0)})
                  </span>
                </div>
                {analysts.length > 0 && (
                  <>
                    <ResearchTable
                      caption="Per-analyst calls &amp; 90-day matured track record"
                      headers={[
                        "Analyst",
                        ...(hasInstitution ? ["Institution"] : []),
                        "Rating",
                        "Target",
                        "Date",
                        "Matured",
                        "Hit rate",
                        "Avg 90d return",
                        "Conf",
                      ]}
                    >
                      {analysts.map((a, idx) => (
                        <tr key={`${a.analyst_id ?? idx}`} className="border-t border-border font-mono text-xs">
                          <td className={`${td} font-sans font-medium text-white`}>{formatCell(a.analyst_name ?? a.analyst_id)}</td>
                          {hasInstitution && <td className={`${td} font-sans text-gray-300`}>{formatCell(a.institution)}</td>}
                          <td className={`${td} tabular-nums`}>{formatCell(a.latest_rating)}</td>
                          <td className={`${td} tabular-nums`}>{formatCell(formatRatio(a.latest_target_price))}</td>
                          <td className={td}>{formatCell(a.latest_date)}</td>
                          <td className={`${td} tabular-nums`}>{formatCell(a.matured_calls)}</td>
                          <td className={`${td} tabular-nums`}>{formatCell(formatPercentFromFraction(a.hit_rate))}</td>
                          <td className={`${td} tabular-nums ${signColor(a.avg_realized_return)}`}>
                            {formatCell(formatPercentFromFraction(a.avg_realized_return))}
                          </td>
                          <td className={`${td} tabular-nums`}>{formatCell(formatRatio(a.confidence))}</td>
                        </tr>
                      ))}
                    </ResearchTable>
                    <p className="text-[11px] text-gray-500">Source dates follow Moomoo vendor timestamps (`vendor_timestamp`); 90-day outcomes evaluated against PIT split-adjusted closes.</p>
                  </>
                )}
              </div>
            );
          })()}
          {supplyExposure && (() => {
            const partners = supplyExposure.partners ?? [];
            const scenarios = supplyExposure.scenario_exposures ?? [];
            return (
              <div className="space-y-3 rounded-xl border border-border bg-card p-5" data-testid="entity-supply-chain-section">
                <div className="flex flex-wrap items-baseline justify-between gap-2">
                  <h2 className="text-base font-semibold text-white">Supply Chain Concentration &amp; Shock Scenarios</h2>
                  <span className="font-mono text-xs text-gray-400">
                    Exposure {formatCell(formatRatio(supplyExposure.exposure_score))} · Partners{" "}
                    {String(supplyExposure.direct_partners ?? 0)} (Suppliers {String(supplyExposure.suppliers_count ?? 0)} / Customers{" "}
                    {String(supplyExposure.customers_count ?? 0)}) · Max share{" "}
                    {formatCell(formatPercentFromFraction(supplyExposure.max_partner_share))} · Conf{" "}
                    {formatCell(formatRatio(supplyExposure.confidence))}
                  </span>
                </div>
                {scenarios.length > 0 && (
                  <ResearchTable
                    caption="Deterministic supply-chain shock scenarios"
                    headers={["Scenario", "Scope", "Shock", "Exposure", "Propagated shock", "Partners", "Class"]}
                  >
                    {scenarios.map((s, idx) => (
                      <tr key={`${s.scenario_id ?? idx}`} className="border-t border-border font-mono text-xs">
                        <td className={`${td} font-sans font-medium text-white`}>{formatCell(s.shock_label ?? s.scenario_id)}</td>
                        <td className={td}>{formatCell(s.target_role)}</td>
                        <td className={`${td} tabular-nums`}>{formatCell(formatPercentFromFraction(s.shock_magnitude))}</td>
                        <td className={`${td} tabular-nums`}>{formatCell(formatRatio(s.exposure_score))}</td>
                        <td className={`${td} tabular-nums`}>{formatCell(formatPercentFromFraction(s.propagated_shock))}</td>
                        <td className={`${td} tabular-nums`}>{formatCell(s.affected_partners)}</td>
                        <td className={`${td} text-amber-300`}>{formatCell(s.claim_class)}</td>
                      </tr>
                    ))}
                  </ResearchTable>
                )}
                {partners.length > 0 && (
                  <ResearchTable
                    caption="10-K disclosed supply-chain partners"
                    headers={["Partner", "Role", "Revenue share", "Conf", "10-K evidence"]}
                  >
                    {partners.map((p, idx) => (
                      <tr key={`${p.partner_id ?? idx}-${p.relation_type ?? idx}`} className="border-t border-border text-xs">
                        <td className={`${td} font-medium text-white`}>{formatCell(p.partner_name ?? p.partner_id)}</td>
                        <td className={`${td} font-mono`}>{formatCell(p.relation_type)}</td>
                        <td className={`${td} font-mono tabular-nums`}>{formatCell(formatPercentFromFraction(p.revenue_share))}</td>
                        <td className={`${td} font-mono tabular-nums`}>{formatCell(formatRatio(p.confidence))}</td>
                        <td className={`${td} max-w-md truncate text-gray-400`} title={p.evidence_quote ?? undefined}>
                          {formatCell(p.evidence_quote)}
                        </td>
                      </tr>
                    ))}
                  </ResearchTable>
                )}
              </div>
            );
          })()}
        </>
      )}
    </section>
  );
}
