import Link from "next/link";
import { api } from "@/client/api";
import { decodeRouteParam, formatCell, formatNumberMagnitude, formatPercentFromFraction, formatRatio, formatSignedRatio, formatTierLabel, formatUsdMagnitude, signColor } from "@/client/format";
import { PEG_CONVENTION_LABELS, PEG_GROWTH_CONVENTIONS, type PegGrowthConvention, valuationBasisLabel } from "@/client/strategy";
import { CardExportButton } from "@/components/card-export-button";
import { EntityBackButton } from "@/components/entity-back-button";
import { EntityFundamentalsList } from "@/components/entity-fundamentals-list";
import { StatBox } from "@/components/entity-stat-card";
import { HeadFreshnessBadge } from "@/components/head-freshness-badge";
import { IconChevronDown, IconChevronRight } from "@/components/icons";
import { InPageTabs, type InPageTabItem } from "@/components/in-page-tabs";
import { confidenceDotClass, formatSignedPercent, gapPillClass, shortPegConvention, splitIssuerLabel } from "@/components/label-utils";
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
  const { ticker, company } = splitIssuerLabel(detail?.label ?? issuerId);
  const themeRows = detail?.themes ?? [];
  const nodeValues = detail?.node_values ?? [];
  const analysts = analystRatings?.analysts ?? [];
  const partners = supplyExposure?.partners ?? [];
  const scenarios = supplyExposure?.scenario_exposures ?? [];
  const hasInstitution = analysts.some((a) => Boolean(a.institution));

  const td = "px-4 py-3";
  const traceHref = latest?.cutoff_at
    ? `/research/trace?issuer_id=${encodeURIComponent(detail?.issuer_id ?? issuerId)}&cutoff=${encodeURIComponent(latest.cutoff_at)}`
    : `/research/trace?issuer_id=${encodeURIComponent(detail?.issuer_id ?? issuerId)}`;

  const tabs: InPageTabItem[] = [];
  if (detail) {
    tabs.push({
      id: "valuation",
      label: "Valuation",
      count: rows.length || undefined,
      content: (
        <div className="space-y-4">
          {nodeValues.length > 0 && (
            <div className="space-y-2">
              <div className="flex items-baseline justify-between gap-2 px-0.5">
                <h2 className="text-sm font-semibold text-white">Key Fundamentals</h2>
                <span className="text-[11px] text-muted-foreground">Tap any row for evidence</span>
              </div>
              <EntityFundamentalsList
                issuerId={detail.issuer_id ?? issuerId}
                cutoffAt={latest?.cutoff_at ?? detail.cutoff_at}
                nodeValues={nodeValues}
              />
            </div>
          )}

          {rows.length > 0 && (
            <div className="space-y-2">
              <h2 className="text-sm font-semibold text-white px-0.5">Decision History</h2>
              <div className="divide-y divide-border/60 overflow-hidden rounded-2xl border border-border/80 bg-card/95 md:hidden">
                {rows.map((r, i) => (
                  <Link
                    key={`${r.trace_id ?? i}-${r.cutoff_at}`}
                    href={`/research/trace?issuer_id=${encodeURIComponent(r.issuer_id)}&cutoff=${encodeURIComponent(r.cutoff_at)}`}
                    className="flex min-h-[60px] items-center justify-between gap-3 px-4 py-2.5 transition active:bg-card-elevated"
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <span className="font-mono text-xs font-semibold text-white">{r.cutoff_at.slice(0, 10)}</span>
                        <span className="font-mono text-[11px] text-muted-foreground">#{r.rank ?? "—"}</span>
                      </div>
                      <div className="mt-0.5 font-mono text-[11px] text-muted-foreground">
                        {formatCell(formatRatio(r.current_multiple))}x → {formatCell(formatRatio(r.target_multiple))}x · Wt {formatCell(formatPercentFromFraction(r.target_weight))}
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-1.5">
                      <span className={`rounded-lg px-2 py-0.5 font-mono text-xs font-semibold ${gapPillClass(r.valuation_gap)}`}>
                        {formatSignedPercent(r.valuation_gap)}
                      </span>
                      <IconChevronRight className="h-3.5 w-3.5 text-muted-foreground" />
                    </div>
                  </Link>
                ))}
              </div>
              <div className="hidden md:block">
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
              </div>
            </div>
          )}
        </div>
      ),
    });

    tabs.push({
      id: "themes",
      label: "Themes",
      count: themeRows.length || undefined,
      content: (
        <div className="space-y-3" data-testid="entity-themes-section">
          {themeRows.length === 0 ? (
            <p className="rounded-2xl border border-border/80 bg-card/90 p-5 text-sm text-muted-foreground">
              No theme revenue partitions published for this issuer yet.
            </p>
          ) : (
            <>
              <div className="divide-y divide-border/60 overflow-hidden rounded-2xl border border-border/80 bg-card/95 md:hidden">
                {themeRows.map((t) => {
                  const shareNum = Number(t.theme_share);
                  const pct = Number.isFinite(shareNum) ? Math.max(0, Math.min(100, Math.round(shareNum * 100))) : 0;
                  const conf = confidenceDotClass(t.confidence as string | number | null | undefined);
                  return (
                    <div key={String(t.theme_id ?? t.theme ?? "")} className="space-y-2 px-4 py-3">
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0">
                          <div className="truncate text-sm font-semibold text-white">{formatCell(t.theme as string | null | undefined)}</div>
                          <div className="mt-0.5 font-mono text-[11px] text-muted-foreground">
                            {formatCell(formatUsdMagnitude(t.in_theme_revenue as string | number | null | undefined))} / {formatCell(formatUsdMagnitude(t.consolidated_revenue as string | number | null | undefined))} · {formatCell(t.segments as number | string | null | undefined)} seg
                          </div>
                        </div>
                        <div className="shrink-0 text-right">
                          <div className="font-mono text-sm font-bold text-accent-hover">{formatCell(formatPercentFromFraction(t.theme_share as string | number | null | undefined))}</div>
                          <span className="inline-flex items-center gap-1 font-mono text-[10px] text-muted-foreground">
                            <span aria-hidden="true" className={`h-1.5 w-1.5 rounded-full ${conf.className}`} />
                            <span>{formatRatio(t.confidence as string | number | null | undefined) ?? "—"}</span>
                          </span>
                        </div>
                      </div>
                      <div className="h-1.5 w-full overflow-hidden rounded-full bg-muted">
                        <div className="h-full rounded-full bg-accent" style={{ width: `${pct}%` }} />
                      </div>
                      <ReasonCodesPills codes={Array.isArray(t.reason_codes) ? (t.reason_codes as string[]) : undefined} />
                    </div>
                  );
                })}
              </div>
              <div className="hidden md:block">
                <ResearchTable caption="Entity themes" headers={["Theme", "Share", "In-theme rev", "Consolidated rev", "Segments", "Confidence", "Status"]}>
                  {themeRows.map((t) => (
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
            </>
          )}
        </div>
      ),
    });

    tabs.push({
      id: "street-supply",
      label: "Street & Supply",
      count: analysts.length + partners.length || undefined,
      content: (
        <div className="space-y-4">
          {analystRatings ? (
            <div className="space-y-2.5" data-testid="entity-analyst-section">
              <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
                <StatBox label="Consensus" value={formatCell(analystRatings.consensus_rating)} />
                <StatBox label="Target Price" value={formatCell(formatRatio(analystRatings.target_price))} />
                <StatBox label="Track Record" value={formatCell(formatRatio(analystRatings.track_record_score))} />
                <StatBox label="Calls (B/H/S)" value={`${analystRatings.buy_count ?? 0}/${analystRatings.hold_count ?? 0}/${analystRatings.sell_count ?? 0}`} />
              </div>
              {analysts.length > 0 && (
                <>
                  <div className="divide-y divide-border/60 overflow-hidden rounded-2xl border border-border/80 bg-card/95 md:hidden">
                    {analysts.map((a, idx) => (
                      <div key={`${a.analyst_id ?? idx}`} className="flex items-center justify-between gap-3 px-4 py-3">
                        <div className="min-w-0">
                          <div className="truncate text-sm font-medium text-white">{formatCell(a.analyst_name ?? a.analyst_id)}</div>
                          <div className="mt-0.5 truncate text-[11px] text-muted-foreground">
                            {a.institution ? `${a.institution} · ` : ""}{formatCell(a.latest_date)} · {formatCell(a.matured_calls)} matured
                          </div>
                        </div>
                        <div className="shrink-0 text-right font-mono">
                          <div className="text-xs font-semibold text-white">
                            {formatCell(a.latest_rating)} · {formatCell(formatRatio(a.latest_target_price))}
                          </div>
                          <div className={`mt-0.5 text-[11px] ${signColor(a.avg_realized_return)}`}>
                            Hit {formatCell(formatPercentFromFraction(a.hit_rate))} · {formatCell(formatPercentFromFraction(a.avg_realized_return))}
                          </div>
                        </div>
                      </div>
                    ))}
                  </div>
                  <div className="hidden md:block">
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
                  </div>
                </>
              )}
            </div>
          ) : (
            <p className="rounded-2xl border border-border/80 bg-card/90 p-4 text-xs text-muted-foreground">No analyst consensus captured yet.</p>
          )}

          {supplyExposure ? (
            <div className="space-y-2.5" data-testid="entity-supply-chain-section">
              <div className="grid grid-cols-3 gap-2.5">
                <StatBox label="Exposure" value={formatCell(formatRatio(supplyExposure.exposure_score))} />
                <StatBox label="Partners" value={`${supplyExposure.direct_partners ?? 0} (${supplyExposure.suppliers_count ?? 0}S/${supplyExposure.customers_count ?? 0}C)`} />
                <StatBox label="Max Share" value={formatCell(formatPercentFromFraction(supplyExposure.max_partner_share))} />
              </div>
              {scenarios.length > 0 && (
                <>
                  <div className="divide-y divide-border/60 overflow-hidden rounded-2xl border border-border/80 bg-card/95 md:hidden">
                    {scenarios.map((s, idx) => (
                      <div key={`${s.scenario_id ?? idx}`} className="flex items-center justify-between gap-3 px-4 py-3">
                        <div className="min-w-0">
                          <div className="truncate text-sm font-medium text-white">{formatCell(s.shock_label ?? s.scenario_id)}</div>
                          <div className="mt-0.5 font-mono text-[11px] text-amber-300">{formatCell(s.claim_class)}</div>
                        </div>
                        <div className="shrink-0 text-right font-mono">
                          <div className="text-xs font-semibold text-rose-300">{formatCell(formatPercentFromFraction(s.propagated_shock))}</div>
                          <div className="text-[10px] text-muted-foreground">Exp {formatCell(formatRatio(s.exposure_score))}</div>
                        </div>
                      </div>
                    ))}
                  </div>
                  <div className="hidden md:block">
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
                  </div>
                </>
              )}
              {partners.length > 0 && (
                <>
                  <div className="divide-y divide-border/60 overflow-hidden rounded-2xl border border-border/80 bg-card/95 md:hidden">
                    {partners.map((p, idx) => (
                      <div key={`${p.partner_id ?? idx}-${p.relation_type ?? idx}`} className="space-y-1 px-4 py-3">
                        <div className="flex items-center justify-between gap-2">
                          <div className="min-w-0 truncate text-sm font-semibold text-white">
                            {formatCell(p.partner_name ?? p.partner_id)}{" "}
                            <span className="font-mono text-[10px] uppercase text-muted-foreground">{formatCell(p.relation_type)}</span>
                          </div>
                          <span className="shrink-0 font-mono text-xs font-semibold text-accent-hover">
                            {formatCell(formatPercentFromFraction(p.revenue_share))}
                          </span>
                        </div>
                        {p.evidence_quote && (
                          <p className="text-[11px] leading-relaxed text-muted-foreground">{p.evidence_quote}</p>
                        )}
                      </div>
                    ))}
                  </div>
                  <div className="hidden md:block">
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
                  </div>
                </>
              )}
            </div>
          ) : (
            <p className="rounded-2xl border border-border/80 bg-card/90 p-4 text-xs text-muted-foreground">No supply-chain disclosures captured yet.</p>
          )}
        </div>
      ),
    });

    tabs.push({
      id: "lineage",
      label: "Lineage",
      count: nodeValues.length || undefined,
      content: (
        <div className="space-y-3">
          <Link
            href={traceHref}
            className="flex min-h-[52px] items-center justify-between rounded-2xl border border-accent/40 bg-accent/10 px-4 py-3 text-sm font-semibold text-white transition hover:bg-accent/20"
          >
            <span>Open Full Filing Lineage (Trace)</span>
            <IconChevronRight className="h-4 w-4 text-accent-hover" />
          </Link>
          {nodeValues.length > 0 && <TraceInputsTable nodeValues={nodeValues} mode="nodes" />}
        </div>
      ),
    });
  }

  return (
    <section aria-labelledby="entity-heading" className="space-y-2.5 sm:space-y-4">
      <div className="flex items-center justify-between gap-2">
        <EntityBackButton />
        <div className="flex items-center gap-1.5">
          <details className="relative">
            <summary className="inline-flex min-h-[36px] cursor-pointer list-none items-center gap-1 rounded-full border border-border bg-card-elevated/90 px-2.5 py-1 text-[11px] font-medium text-gray-200 select-none sm:min-h-0">
              <span className="text-muted-foreground">PEG:</span>
              <span className="font-semibold text-white">{shortPegConvention(convention)}</span>
              <IconChevronDown className="h-3 w-3 text-muted-foreground" />
            </summary>
            <div className="absolute right-0 z-30 mt-1.5 w-44 rounded-xl border border-border bg-[#151a2b]/98 p-1 shadow-xl shadow-black/70 backdrop-blur-xl">
              {PEG_GROWTH_CONVENTIONS.map((c) => (
                <Link
                  key={c}
                  href={`/research/entities/${encodeURIComponent(issuerId)}?convention=${c}`}
                  className={
                    c === convention
                      ? "block rounded-lg bg-accent/20 px-3 py-2 text-xs font-semibold text-white"
                      : "block rounded-lg px-3 py-2 text-xs font-medium text-gray-300 hover:bg-card-elevated"
                  }
                >
                  {PEG_CONVENTION_LABELS[c]}
                </Link>
              ))}
            </div>
          </details>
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
          {/* Hero Quote Block (Screen 1) */}
          <div className="rounded-2xl border border-border/80 bg-card/95 p-3.5 sm:p-4" data-testid="entity-basic-info">
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                  <h1 id="entity-heading" className="text-xl font-bold tracking-tight text-white sm:text-2xl">
                    {detail.basic_info?.primary_ticker ?? ticker}
                  </h1>
                  {latest?.tier && (
                    <span className="rounded-full border border-sky-700/60 bg-sky-950/70 px-2 py-0.5 text-[10px] font-semibold uppercase text-sky-300">
                      {formatTierLabel(latest.tier)}
                    </span>
                  )}
                  <span className="sr-only" data-evidence={detail.issuer_id ?? issuerId}>
                    {detail.issuer_id ?? issuerId}
                  </span>
                </div>
                <p className="mt-0.5 truncate text-xs text-muted-foreground">
                  {[company || detail.basic_info?.canonical_name, detail.basic_info?.primary_exchange, detail.basic_info?.sector_gics_or_sic]
                    .filter(Boolean)
                    .join(" · ")}
                </p>
              </div>
              {detail.basic_info && (
                <div className="shrink-0 text-right">
                  <div className="font-mono text-xl font-bold tabular-nums text-white sm:text-2xl">
                    {detail.basic_info.close_price ? `$${formatRatio(detail.basic_info.close_price)}` : "—"}
                  </div>
                  <div className="mt-0.5 flex items-center justify-end gap-1.5 font-mono text-[11px] text-muted-foreground">
                    <span>Cap {formatCell(formatUsdMagnitude(detail.basic_info.market_cap))}</span>
                    <ConfidenceBadge confidence={detail.basic_info.market_cap_confidence} compact />
                  </div>
                </div>
              )}
            </div>
            <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2 border-t border-border/60 pt-2">
              <HeadFreshnessBadge
                ageHours={detail.head_age_hours}
                limitHours={detail.head_limit_hours}
                freshness={detail.head_freshness}
                cutoffAt={detail.cutoff_at}
                governed={detail.governed}
              />
              {detail.basic_info && (
                <span className="font-mono text-[10px] text-muted-foreground">
                  Shares {formatCell(formatNumberMagnitude(detail.basic_info.shares_outstanding))} · FYE {formatCell(detail.basic_info.fiscal_year_end)} · CIK {formatCell(detail.basic_info.cik)}
                </span>
              )}
            </div>
          </div>

          {/* 2×2 Hero Valuation Scorecard (Screen 1) */}
          <div className="grid grid-cols-2 gap-2.5 lg:grid-cols-4">
            <StatBox
              label={`Gap (${basisLabel})${latest?.rank != null ? ` · #${latest.rank}` : ""}`}
              value={formatSignedPercent(latest?.valuation_gap)}
            />
            <StatBox
              label={`Current → Target ${basisLabel}`}
              value={`${formatCell(formatRatio(latest?.current_multiple))}x → ${formatCell(formatRatio(latest?.target_multiple))}x`}
            />
            <StatBox
              label="Labor Efficiency"
              value={formatCell(formatUsdMagnitude(latest?.capital_adjusted_labor_efficiency))}
            />
            <StatBox
              label={`PEG (${shortPegConvention(convention)})`}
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

          {/* 4 Instant In-Page Segmented Tabs */}
          <InPageTabs tabs={tabs} defaultTab="valuation" ariaLabel="Entity detail sections" />
        </>
      )}
    </section>
  );
}
