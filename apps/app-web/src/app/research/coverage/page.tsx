import Link from "next/link";
import { api } from "@/client/api";
import { formatCell, formatMacroValue, formatNumberMagnitude, formatShortSha, formatUsdMagnitude, formatUtcMinute } from "@/client/format";
import { DASHBOARD_STRATEGY_ID, WIDE_PANEL_INPUT_COLUMNS } from "@/client/strategy";
import { DataTable, EmptyNotice } from "@/components/data-table";
import { HeadFreshnessBadge } from "@/components/head-freshness-badge";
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
  return (
    <section aria-labelledby="coverage-heading" className="space-y-6 sm:space-y-8">
      <div className="flex flex-col gap-3 sm:flex-row sm:flex-wrap sm:items-start sm:justify-between">
        <div className="min-w-0">
          <h1 id="coverage-heading" className="text-2xl font-bold tracking-tight text-white sm:text-3xl">Universe input coverage</h1>
          <p className="mt-1.5 text-sm text-muted-foreground">
            Excluded subjects, wide-panel inputs, governed universes, and macro curve from <code className="text-accent-hover">/api/v1/panel/*</code>.
          </p>
        </div>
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
      {error && <ReadStateNotice state={{ kind: "error", message: error }} />}
      {cov && !cov.available && <ReadStateNotice state={{ kind: "unavailable", reason: cov.reason ?? "unavailable" }} />}
      {cov?.available && (
        <>
          <div className="grid grid-cols-3 gap-2.5 sm:max-w-md sm:gap-3">
            <div className="rounded-2xl border border-border/80 bg-card/90 p-3">
              <div className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">Usable</div>
              <div className="mt-1 font-mono text-xl font-bold text-emerald-300">{decisions.length - excluded.length}</div>
            </div>
            <div className="rounded-2xl border border-border/80 bg-card/90 p-3">
              <div className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">Total</div>
              <div className="mt-1 font-mono text-xl font-bold text-white">{decisions.length}</div>
            </div>
            <div className="rounded-2xl border border-border/80 bg-card/90 p-3">
              <div className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">Excluded</div>
              <div className="mt-1 font-mono text-xl font-bold text-amber-300">{excluded.length}</div>
            </div>
          </div>
          <p className="text-xs text-muted-foreground">{decisions.length - excluded.length} usable / {decisions.length} total ({excluded.length} excluded)</p>
          <div className="space-y-3">
            <h2 className="text-lg font-semibold text-white">Wide panel input coverage</h2>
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
          <div className="space-y-3">
            <h2 className="text-lg font-semibold text-white">Excluded issuers</h2>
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
      )}
      <div className="space-y-4">
        <h2 className="text-lg font-semibold text-white">Governed universes</h2>
        {heads.length === 0 && <EmptyNotice>No governed universe heads published yet.</EmptyNotice>}
        {heads.map((head) => {
          const kind = String(head.kind ?? "");
          const rows = data?.universes?.members?.[kind] ?? [];
          return (
            <div key={kind} className="space-y-3">
              <div>
                <h3 className="font-mono text-base font-semibold text-accent-hover">{String(head.universe_id ?? "")}</h3>
                <p className="text-xs text-muted-foreground">
                  {kind} · seq {String(head.sequence ?? "")} · {String(head.instrument_count ?? 0)} instruments · mapping {formatShortSha(String(head.mapping_sha256 ?? ""))}
                </p>
              </div>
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
          );
        })}
      </div>
      <div className="space-y-4">
        <h2 className="text-lg font-semibold text-white">Macro base data</h2>
        {macro && !macro.available && <ReadStateNotice state={{ kind: "unavailable", reason: macro.reason ?? "unavailable" }} />}
        {macro?.available && (
          <>
            <div className="grid gap-3 sm:gap-4 md:grid-cols-3" data-macro-series="cards">
              {series.map((item) => {
                const latest = item.latest as Record<string, unknown> | null | undefined;
                return (
                  <article key={item.series_id} data-series-id={item.series_id} data-fresh={item.is_fresh ? "true" : "false"} className="rounded-2xl border border-border/80 bg-card/90 p-5 shadow-sm">
                    <div className="flex items-center justify-between gap-2">
                      <h3 className="font-semibold text-white">{item.label}</h3>
                      <span className={`rounded-full border px-2.5 py-0.5 font-mono text-[10px] font-medium ${item.is_fresh ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-300" : "border-amber-500/40 bg-amber-500/10 text-amber-300"}`}>
                        {item.is_fresh ? "fresh" : "stale"}
                      </span>
                    </div>
                    <p className="mt-0.5 text-xs font-mono text-muted-foreground">{item.series_id}</p>
                    <p className="mt-3 font-mono text-3xl font-bold text-white">{formatCell(latest ? formatMacroValue(item.unit, String(latest.value ?? "")) : null)}</p>
                    <p className="mt-1.5 text-xs text-muted-foreground">
                      {latest ? `${latest.observation_date} · ${latest.source} · ${formatUtcMinute(String(latest.fetched_at ?? ""))}` : "no observation"}
                    </p>
                  </article>
                );
              })}
            </div>
            {dates.length > 0 && (
              <div className="overflow-x-auto rounded-2xl border border-border/80 bg-card/90 p-4" tabIndex={0} role="region" aria-label="Macro monthly observations" data-macro-series="months">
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
    </section>
  );
}
