import Link from "next/link";
import { api } from "@/client/api";
import { decodeRouteParam, formatCell, formatNumberMagnitude, formatPercentFromFraction, formatRatio, formatSignedRatio, formatTierLabel, formatUsdMagnitude, signColor } from "@/client/format";
import { PEG_CONVENTION_LABELS, PEG_GROWTH_CONVENTIONS, type PegGrowthConvention, valuationBasisLabel } from "@/client/strategy";
import { CardExportButton } from "@/components/card-export-button";
import { StatBox } from "@/components/entity-stat-card";
import { HeadFreshnessBadge } from "@/components/head-freshness-badge";
import { IconArrowLeft } from "@/components/icons";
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
  const pill = "rounded-full border px-2.5 py-0.5 text-xs";
  return (
    <section aria-labelledby="entity-heading" className="space-y-5 sm:space-y-6">
      <div>
        <Link
          href="/research/rankings"
          className="inline-flex items-center gap-1.5 rounded-full border border-border bg-card px-3 py-1.5 text-xs font-medium text-gray-300 transition hover:border-accent hover:text-white active:opacity-80"
        >
          <IconArrowLeft className="h-3.5 w-3.5" />
          <span>Rankings</span>
        </Link>
      </div>

      <div className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
        <div className="min-w-0 space-y-3">
          <div className="flex flex-wrap items-center gap-2.5">
            <h1 id="entity-heading" className="text-2xl font-bold tracking-tight text-white sm:text-3xl">{detail?.label ?? issuerId}</h1>
            <span className={`${pill} border-border bg-card font-mono text-muted-foreground`} data-evidence={detail?.issuer_id ?? issuerId}>{detail?.issuer_id ?? issuerId}</span>
            {latest?.tier && <span className={`${pill} border-sky-700/60 bg-sky-950/70 font-semibold text-sky-300`}>{formatTierLabel(latest.tier)}</span>}
          </div>
          <div className="ios-segmented max-w-full overflow-x-auto no-scrollbar text-xs" role="group" aria-label="PEG growth convention">
            {PEG_GROWTH_CONVENTIONS.map((c) => (
              <Link
                key={c}
                href={`/research/entities/${encodeURIComponent(issuerId)}?convention=${c}`}
                className={
                  c === convention
                    ? "whitespace-nowrap rounded-lg bg-accent/20 px-3 py-1.5 font-semibold text-white ring-1 ring-inset ring-accent/50"
                    : "whitespace-nowrap rounded-lg px-3 py-1.5 font-medium text-muted-foreground hover:bg-card-elevated hover:text-white"
                }
              >
                {PEG_CONVENTION_LABELS[c]}
              </Link>
            ))}
          </div>
        </div>
        <div className="flex flex-col items-start gap-2.5 sm:flex-row sm:flex-wrap sm:items-center lg:flex-col lg:items-end">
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
            <div className="rounded-2xl border border-border/80 bg-card/90 p-4 sm:p-5" data-testid="entity-basic-info">
              <div className="mb-3 text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">Stock Basic Profile &amp; Confidence</div>
              <div className="grid grid-cols-2 gap-3.5 text-xs lg:grid-cols-4">
                <div className="min-w-0">
                  <div className="text-muted-foreground">Ticker / Exchange</div>
                  <div className="mt-1 font-mono text-sm font-medium text-white">
                    {formatCell(detail.basic_info.primary_ticker)} · {formatCell(detail.basic_info.primary_exchange)}
                  </div>
                </div>
                <div className="min-w-0">
                  <div className="text-muted-foreground">CIK / SIC Sector</div>
                  <div className="mt-1 font-mono text-sm font-medium text-white">
                    {formatCell(detail.basic_info.cik)} · {formatCell(detail.basic_info.sector_gics_or_sic)}
                  </div>
                </div>
                <div className="min-w-0">
                  <div className="text-muted-foreground">Market Cap (Conf)</div>
                  <div className="mt-1 flex flex-wrap items-center gap-2 font-mono text-sm font-medium text-white">
                    <span>{formatCell(formatUsdMagnitude(detail.basic_info.market_cap))}</span>
                    <ConfidenceBadge confidence={detail.basic_info.market_cap_confidence} />
                  </div>
                </div>
                <div className="min-w-0">
                  <div className="text-muted-foreground">Close · Shares · FYE</div>
                  <div className="mt-1 font-mono text-sm font-medium text-white">
                    {formatCell(formatRatio(detail.basic_info.close_price))} · {formatCell(formatNumberMagnitude(detail.basic_info.shares_outstanding))} · {formatCell(detail.basic_info.fiscal_year_end)}
                  </div>
                </div>
              </div>
            </div>
          )}

          <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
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
                <tr key={`${r.trace_id ?? i}-${r.cutoff_at}`} className="border-t border-border/70">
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
                      <div className="mt-1 font-mono text-[10px] text-muted-foreground">
                        {r.source_evidence_status}
                      </div>
                    )}
                  </td>
                  <td className={td}><Link href={`/research/trace?issuer_id=${encodeURIComponent(r.issuer_id)}&cutoff=${encodeURIComponent(r.cutoff_at)}`} className="text-accent-hover hover:underline text-xs font-medium">trace →</Link></td>
                </tr>
              ))}
            </ResearchTable>
          )}

          {(detail.themes?.length ?? 0) > 0 && (
            <div className="space-y-2.5" data-testid="entity-themes-section">
              <h2 className="text-base font-semibold text-white">Theme purity</h2>
              <ResearchTable caption="Entity themes" headers={["Theme", "Share", "In-theme rev", "Consolidated rev", "Segments", "Confidence", "Status"]}>
                {(detail.themes ?? []).map((t) => (
                  <tr key={String(t.theme_id ?? t.theme ?? "")} className="border-t border-border/70 font-mono text-xs">
                    <th scope="row" className={`${td} font-sans font-medium`}>{formatCell(t.theme as string | null | undefined)}</th>
                    <td className={td}>{formatCell(formatPercentFromFraction(t.theme_share as string | number | null | undefined))}</td>
                    <td className={td}>{formatCell(formatUsdMagnitude(t.in_theme_revenue as string | number | null | undefined))}</td>
                    <td className={td}>{formatCell(formatUsdMagnitude(t.consolidated_revenue as string | number | null | undefined))}</td>
                    <td className={td}>{formatCell(t.segments as number | string | null | undefined)}</td>
                    <td className={td}><ConfidenceBadge confidence={t.confidence as string | number | null | undefined} /></td>
                    <td className={td}>
                      <AvailabilityBadge status={String(t.availability_status ?? "unavailable")} />
                      {typeof t.source_evidence_status === "string" && t.source_evidence_status && (
                        <div className="mt-1 font-mono text-[10px] text-muted-foreground">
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

          {(detail.node_values?.length ?? 0) > 0 && (
            <div className="rounded-2xl border border-border/80 bg-card/90 p-4 sm:p-5">
              <h2 className="text-base font-semibold text-white">Metric forest nodes</h2>
              <TraceInputsTable nodeValues={detail.node_values ?? []} mode="nodes" />
            </div>
          )}

          {analystRatings && (() => {
            const analysts = analystRatings.analysts ?? [];
            const hasInstitution = analysts.some((a) => Boolean(a.institution));
            return (
              <div className="space-y-3 rounded-2xl border border-border/80 bg-card/90 p-4 sm:p-5" data-testid="entity-analyst-section">
                <div className="flex flex-col gap-1.5 sm:flex-row sm:flex-wrap sm:items-baseline sm:justify-between">
                  <h2 className="text-base font-semibold text-white">Analyst Consensus &amp; Matured Track Record</h2>
                  <span className="font-mono text-xs text-muted-foreground">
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
                      filterPlaceholder="Filter analyst or firm…"
                    >
                      {analysts.map((a, idx) => (
                        <tr key={`${a.analyst_id ?? idx}`} className="border-t border-border/70 font-mono text-xs">
                          <th scope="row" className={`${td} font-sans font-medium text-white`}>{formatCell(a.analyst_name ?? a.analyst_id)}</th>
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
                    <p className="text-[11px] text-muted-foreground">Source dates follow Moomoo vendor timestamps (`vendor_timestamp`); 90-day outcomes evaluated against PIT split-adjusted closes.</p>
                  </>
                )}
              </div>
            );
          })()}

          {supplyExposure && (() => {
            const partners = supplyExposure.partners ?? [];
            const scenarios = supplyExposure.scenario_exposures ?? [];
            return (
              <div className="space-y-3 rounded-2xl border border-border/80 bg-card/90 p-4 sm:p-5" data-testid="entity-supply-chain-section">
                <div className="flex flex-col gap-1.5 sm:flex-row sm:flex-wrap sm:items-baseline sm:justify-between">
                  <h2 className="text-base font-semibold text-white">Supply Chain Concentration &amp; Shock Scenarios</h2>
                  <span className="font-mono text-xs text-muted-foreground">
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
                      <tr key={`${s.scenario_id ?? idx}`} className="border-t border-border/70 font-mono text-xs">
                        <th scope="row" className={`${td} font-sans font-medium text-white`}>{formatCell(s.shock_label ?? s.scenario_id)}</th>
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
                      <tr key={`${p.partner_id ?? idx}-${p.relation_type ?? idx}`} className="border-t border-border/70 text-xs">
                        <th scope="row" className={`${td} font-medium text-white`}>{formatCell(p.partner_name ?? p.partner_id)}</th>
                        <td className={`${td} font-mono`}>{formatCell(p.relation_type)}</td>
                        <td className={`${td} font-mono tabular-nums`}>{formatCell(formatPercentFromFraction(p.revenue_share))}</td>
                        <td className={`${td} font-mono tabular-nums`}>{formatCell(formatRatio(p.confidence))}</td>
                        <td className={`${td} max-w-md text-muted-foreground sm:truncate`} title={p.evidence_quote ?? undefined}>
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
