import Link from "next/link";
import { api } from "@/client/api";
import { formatCell, formatMacroValue, formatNumberMagnitude, formatShortSha, formatUsdMagnitude, formatUtcMinute } from "@/client/format";
import { DASHBOARD_STRATEGY_ID, WIDE_PANEL_INPUT_COLUMNS } from "@/client/strategy";
import { DataTable, EmptyNotice } from "@/components/data-table";
import { HeadFreshnessBadge } from "@/components/head-freshness-badge";
import { IconChevronRight } from "@/components/icons";
import { InPageTabs, type InPageTabItem } from "@/components/in-page-tabs";
import { confidenceDotClass, splitIssuerLabel } from "@/components/label-utils";
import { MobileListShell } from "@/components/mobile-list-shell";
import { PanelNodeTd } from "@/components/panel-node-cell";
import { ReadStateNotice } from "@/components/read-state";
import { ResearchTable } from "@/components/research-table";
import { loadAuthed } from "../../_load";

export const dynamic = "force-dynamic";

export default async function CoveragePage() {
  const { data, error } = await loadAuthed("/research/coverage", async (opts) => {
    const [coverage, universes, macro] = await Promise.all([
      api.getPanelCoverage({ strategy_id: DASHBOARD_STRATEGY_ID }, opts),
      api.getPanelUniverses(opts),
      api.getPanelMacro(opts),
    ]);
    return { coverage, universes, macro };
  });

  const cov = data?.coverage ?? null;
  const decisions = cov?.decisions ?? [];
  const excluded = decisions.filter((d) => !d.eligible);
  const widePanel = cov?.wide_panel ?? {};
  const heads = data?.universes?.heads ?? [];
  const macro = data?.macro ?? null;
  const series = macro?.series ?? [];
  const months = macro?.months ?? [];
  const dates = Array.from(new Set(months.map((m) => String(m.observation_date))));
  const valueOf = new Map(months.map((m) => [`${m.observation_date}|${m.series_id}`, String(m.value)]));
  const td = "px-4 py-3";

  const tabs: InPageTabItem[] = [
    {
      id: "panel",
      label: "Panel",
      count: decisions.length || undefined,
      content: !cov?.available ? (
        <p className="rounded-2xl border border-border/80 bg-card/90 p-5 text-sm text-muted-foreground">Panel coverage is not available.</p>
      ) : (
        <>
          {/* Mobile compact 1-row-per-issuer readiness list (zero empty bank-only rows) */}
          <div className="md:hidden">
            <MobileListShell placeholder="Filter ticker or company…">
              {decisions.map((d) => {
                const { ticker, company } = splitIssuerLabel(d.label);
                const cells = widePanel[d.issuer_id] ?? {};
                const populatedCols = WIDE_PANEL_INPUT_COLUMNS.filter((col) => Boolean(cells[col.key]?.value));
                const avgConf = populatedCols.length > 0
                  ? populatedCols.reduce((s, col) => s + Number(cells[col.key]?.confidence ?? 0), 0) / populatedCols.length
                  : NaN;
                const conf = confidenceDotClass(Number.isFinite(avgConf) && avgConf > 0 ? avgConf : null);
                return (
                  <Link
                    key={d.issuer_id}
                    href={`/research/entities/${encodeURIComponent(d.issuer_id)}`}
                    data-filter-text={`${ticker} ${company} ${d.outcome}`}
                    className="flex min-h-[64px] items-center justify-between gap-2.5 px-3.5 py-2.5 transition active:bg-card-elevated"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5">
                        <span className="truncate text-sm font-bold text-white">{ticker}</span>
                        <span
                          className={`rounded-full px-1.5 py-0.5 text-[10px] font-semibold ${
                            d.eligible
                              ? "bg-emerald-500/15 text-emerald-300"
                              : "bg-amber-500/15 text-amber-300"
                          }`}
                        >
                          {d.eligible ? "usable" : "excluded"}
                        </span>
                      </div>
                      <div className="mt-0.5 truncate text-[11px] text-muted-foreground">
                        {d.eligible ? (company || ticker) : (d.exclusion_label || d.exclusion_reason || company || ticker)}
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-2">
                      <div className="text-right font-mono">
                        <div className="text-xs font-semibold text-gray-200 tabular-nums">
                          {populatedCols.length}/{WIDE_PANEL_INPUT_COLUMNS.length}
                        </div>
                        <div className="mt-0.5 inline-flex items-center gap-1 text-[9px] text-muted-foreground">
                          <span aria-hidden="true" className={`h-1.5 w-1.5 rounded-full ${conf.className}`} />
                          <span>{conf.band ?? "n/a"}</span>
                        </div>
                      </div>
                      <IconChevronRight className="h-3.5 w-3.5 text-muted-foreground/70" />
                    </div>
                  </Link>
                );
              })}
            </MobileListShell>
          </div>

          {/* Desktop full wide panel table */}
          <div className="hidden md:block">
            <ResearchTable
              caption="Wide panel inputs"
              headers={["Issuer", ...WIDE_PANEL_INPUT_COLUMNS.map((c) => c.label), "Trace"]}
              filterPlaceholder="Filter issuer…"
            >
              {decisions.map((d) => {
                const cells = widePanel[d.issuer_id] ?? {};
                return (
                  <tr key={d.issuer_id} className="border-t border-border/70">
                    <th scope="row" className={`${td} font-medium`}>
                      <Link href={`/research/entities/${encodeURIComponent(d.issuer_id)}`} className="text-accent-hover hover:underline" title={d.issuer_id}>{d.label}</Link>
                    </th>
                    {WIDE_PANEL_INPUT_COLUMNS.map((col) => {
                      const node = cells[col.key];
                      const fmt = node?.value ? (col.monetary ? formatUsdMagnitude(node.value) : formatNumberMagnitude(node.value)) : null;
                      return <PanelNodeTd key={col.key} node={node} formatted={fmt} />;
                    })}
                    <td className={td}><Link href={`/research/trace?issuer_id=${encodeURIComponent(d.issuer_id)}&cutoff=${encodeURIComponent(d.cutoff_at)}`} className="text-accent-hover hover:underline text-xs font-medium">trace →</Link></td>
                  </tr>
                );
              })}
            </ResearchTable>
          </div>
        </>
      ),
    },
    {
      id: "macro",
      label: "Macro",
      count: series.length || undefined,
      content: (
        <div className="space-y-3">
          {macro && !macro.available && <ReadStateNotice state={{ kind: "unavailable", reason: macro.reason ?? "unavailable" }} />}
          {macro?.available && (
            <>
              <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3" data-macro-series="cards">
                {series.map((item) => {
                  const latest = item.latest as Record<string, unknown> | null | undefined;
                  return (
                    <article key={item.series_id} data-series-id={item.series_id} data-fresh={item.is_fresh ? "true" : "false"} className="rounded-2xl border border-border/80 bg-card/95 p-4">
                      <div className="flex items-center justify-between gap-2">
                        <h3 className="text-sm font-semibold text-white">{item.label}</h3>
                        <span className={`rounded-full border px-2 py-0.5 font-mono text-[10px] font-medium ${item.is_fresh ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-300" : "border-amber-500/40 bg-amber-500/10 text-amber-300"}`}>
                          {item.is_fresh ? "fresh" : "stale"}
                        </span>
                      </div>
                      <p className="mt-2 font-mono text-2xl font-bold text-white">{formatCell(latest ? formatMacroValue(item.unit, String(latest.value ?? "")) : null)}</p>
                      <p className="mt-1 text-[11px] text-muted-foreground">
                        {latest ? `${latest.observation_date} · ${latest.source} · ${formatUtcMinute(String(latest.fetched_at ?? ""))}` : "no observation"}
                      </p>
                    </article>
                  );
                })}
              </div>
              {dates.length > 0 && (
                <div className="overflow-x-auto rounded-2xl border border-border/80 bg-card/90 p-3.5" tabIndex={0} role="region" aria-label="Macro monthly observations" data-macro-series="months">
                  <DataTable headers={["Date", ...series.map((s) => s.series_id)]} className="w-full text-left text-xs font-mono">
                    {dates.slice(0, 24).map((d) => (
                      <tr key={d} className="border-t border-border/70">
                        <td className="py-2 pr-4 whitespace-nowrap">{d}</td>
                        {series.map((s) => {
                          const raw = valueOf.get(`${d}|${s.series_id}`) ?? null;
                          return <td key={s.series_id} className="py-2 pr-4 whitespace-nowrap">{formatCell(raw ? (formatMacroValue(s.unit, raw) ?? raw) : null)}</td>;
                        })}
                      </tr>
                    ))}
                  </DataTable>
                </div>
              )}
            </>
          )}
        </div>
      ),
    },
    {
      id: "excluded",
      label: "Excluded",
      count: excluded.length || undefined,
      content: excluded.length === 0 ? (
        <p className="rounded-2xl border border-border/80 bg-card/90 p-5 text-sm text-muted-foreground">No excluded issuers in the current panel.</p>
      ) : (
        <>
          <div className="md:hidden">
            <MobileListShell placeholder="Filter excluded issuer…">
              {excluded.map((d) => {
                const { ticker, company } = splitIssuerLabel(d.label);
                return (
                  <Link
                    key={d.issuer_id}
                    href={`/research/trace?issuer_id=${encodeURIComponent(d.issuer_id)}&cutoff=${encodeURIComponent(d.cutoff_at)}`}
                    data-filter-text={`${ticker} ${company} ${d.exclusion_reason ?? ""} ${d.exclusion_label ?? ""}`}
                    className="flex min-h-[64px] items-center justify-between gap-2.5 px-3.5 py-2.5 active:bg-card-elevated"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2">
                        <span className="text-sm font-bold text-white">{ticker}</span>
                        <span className="font-mono text-[10px] text-amber-300">{formatCell(d.exclusion_reason)}</span>
                      </div>
                      <div className="mt-0.5 truncate text-[11px] text-muted-foreground">{formatCell(d.exclusion_label)}</div>
                    </div>
                    <IconChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                  </Link>
                );
              })}
            </MobileListShell>
          </div>
          <div className="hidden md:block">
            <ResearchTable
              caption="Excluded issuers"
              headers={["Issuer", "Outcome", "Reason code", "Explanation", "Cutoff", "Trace"]}
              filterPlaceholder="Filter excluded issuer or reason…"
            >
              {excluded.map((d) => (
                <tr key={d.issuer_id} className="border-t border-border/70">
                  <th scope="row" className={`${td} font-medium`}>
                    <Link href={`/research/entities/${encodeURIComponent(d.issuer_id)}`} className="text-accent-hover hover:underline" title={d.issuer_id}>{d.label}</Link>
                  </th>
                  <td className={`${td} font-mono text-xs`}>{d.outcome}</td>
                  <td className={`${td} font-mono text-xs`}>{formatCell(d.exclusion_reason)}</td>
                  <td className={`${td} text-xs text-gray-300`}>{formatCell(d.exclusion_label)}</td>
                  <td className={`${td} font-mono text-xs`}>{d.cutoff_at}</td>
                  <td className={td}><Link href={`/research/trace?issuer_id=${encodeURIComponent(d.issuer_id)}&cutoff=${encodeURIComponent(d.cutoff_at)}`} className="text-accent-hover hover:underline text-xs font-medium">trace →</Link></td>
                </tr>
              ))}
            </ResearchTable>
          </div>
        </>
      ),
    },
    {
      id: "universes",
      label: "Universes",
      count: heads.length || undefined,
      content: heads.length === 0 ? (
        <EmptyNotice>No governed universe heads published yet.</EmptyNotice>
      ) : (
        <div className="space-y-4">
          {heads.map((head) => {
            const kind = String(head.kind ?? "");
            const rows = data?.universes?.members?.[kind] ?? [];
            return (
              <div key={kind} className="space-y-2.5">
                <div className="flex flex-wrap items-baseline justify-between gap-2">
                  <h3 className="font-mono text-sm font-semibold text-accent-hover">{String(head.universe_id ?? "")}</h3>
                  <span className="font-mono text-[11px] text-muted-foreground">
                    seq {String(head.sequence ?? "")} · {String(head.instrument_count ?? 0)} issuers · {formatShortSha(String(head.mapping_sha256 ?? ""))}
                  </span>
                </div>
                <div className="md:hidden">
                  <MobileListShell placeholder={`Filter ${kind} ticker…`}>
                    {rows.map((m) => (
                      <div
                        key={String(m.ticker ?? "")}
                        data-filter-text={`${String(m.ticker ?? "")} ${String(m.company_name ?? "")}`}
                        className="flex min-h-[54px] items-center justify-between gap-2 px-3.5 py-2"
                      >
                        <div className="min-w-0">
                          <div className="font-mono text-sm font-bold text-white">{String(m.ticker ?? "")}</div>
                          <div className="truncate text-[11px] text-muted-foreground">{String(m.company_name ?? "")}</div>
                        </div>
                        <div className="shrink-0 text-right font-mono text-xs text-gray-200">
                          {formatCell(formatUsdMagnitude(m.market_cap as string | null))}
                        </div>
                      </div>
                    ))}
                  </MobileListShell>
                </div>
                <div className="hidden md:block">
                  <ResearchTable
                    caption={`Universe ${kind}`}
                    headers={["Ticker", "Company", "CIK", "FIGI", "Market cap", "As of", "Source bytes"]}
                    filterPlaceholder="Filter ticker or company…"
                  >
                    {rows.map((m) => (
                      <tr key={String(m.ticker ?? "")} className="border-t border-border/70 font-mono text-xs">
                        <th scope="row" className="px-3 py-2 font-semibold">{String(m.ticker ?? "")}</th>
                        <td className="px-3 py-2 font-sans">{String(m.company_name ?? "")}</td>
                        <td className="px-3 py-2">{formatCell(m.cik as number | null)}</td>
                        <td className="px-3 py-2">{formatCell(m.figi as string | null)}</td>
                        <td className="px-3 py-2">{formatCell(formatUsdMagnitude(m.market_cap as string | null))}</td>
                        <td className="px-3 py-2">{String(m.as_of ?? "")}</td>
                        <td className="px-3 py-2">{String(m.source ?? "")} · {formatShortSha(String(m.fetch_sha256 ?? ""))}</td>
                      </tr>
                    ))}
                  </ResearchTable>
                </div>
              </div>
            );
          })}
        </div>
      ),
    },
  ];

  return (
    <section aria-labelledby="coverage-heading" className="space-y-3 sm:space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <h1 id="coverage-heading" className="text-xl font-bold tracking-tight text-white sm:text-2xl">Coverage</h1>
          {cov?.cutoff_at && (
            <HeadFreshnessBadge
              ageHours={cov.head_age_hours}
              limitHours={cov.head_limit_hours}
              freshness={cov.head_freshness}
              cutoffAt={cov.cutoff_at}
              governed={cov.governed}
            />
          )}
        </div>
      </div>

      {error && <ReadStateNotice state={{ kind: "error", message: error }} />}
      {cov && !cov.available && <ReadStateNotice state={{ kind: "unavailable", reason: cov.reason ?? "unavailable" }} />}

      {cov?.available && (
        <div className="grid grid-cols-3 gap-2 sm:max-w-md sm:gap-3">
          <div className="rounded-2xl border border-border/80 bg-card/95 px-3 py-2.5">
            <div className="text-[10px] font-medium uppercase tracking-wide text-muted-foreground">Usable</div>
            <div className="mt-0.5 font-mono text-lg font-bold text-emerald-300">{decisions.length - excluded.length}</div>
          </div>
          <div className="rounded-2xl border border-border/80 bg-card/95 px-3 py-2.5">
            <div className="text-[10px] font-medium uppercase tracking-wide text-muted-foreground">Total</div>
            <div className="mt-0.5 font-mono text-lg font-bold text-white">{decisions.length}</div>
          </div>
          <div className="rounded-2xl border border-border/80 bg-card/95 px-3 py-2.5">
            <div className="text-[10px] font-medium uppercase tracking-wide text-muted-foreground">Excluded</div>
            <div className="mt-0.5 font-mono text-lg font-bold text-amber-300">{excluded.length}</div>
          </div>
        </div>
      )}

      <InPageTabs tabs={tabs} defaultTab="panel" ariaLabel="Coverage sections" />
    </section>
  );
}
