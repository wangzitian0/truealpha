import Link from "next/link";
import { api } from "@/client/api";
import { formatCell, formatPercentFromFraction, formatShortSha } from "@/client/format";
import { classifiedShare } from "@/client/strategy";
import { HeadFreshnessBadge } from "@/components/head-freshness-badge";
import { AvailabilityBadge, ConfidenceBadge, ReadStateNotice, ReasonCodesPills } from "@/components/read-state";
import { ResearchTable } from "@/components/research-table";
import { loadAuthed } from "../../_load";

export const dynamic = "force-dynamic";

function millions(value: string): string {
  const n = value.trim() ? Number(value) : NaN;
  return Number.isFinite(n) ? `${(n / 1_000_000).toLocaleString("en-US", { maximumFractionDigits: 0 })}` : "—";
}

const THEMES_PAGE_SIZE = 20;

export default async function ThemesPage(
  props?: { searchParams?: Promise<{ page?: string }> },
) {
  const sp = props?.searchParams ? await props.searchParams : {};
  const parsedPage = Number.parseInt(sp?.page ?? "1", 10);
  const currentPage = Number.isFinite(parsedPage) && parsedPage >= 1 ? parsedPage : 1;
  const { data, error } = await loadAuthed("/research/themes", (opts) => api.getThemes(opts));
  const groups = data?.groups ?? [];
  const unvisitedCount = Number(data?.unvisited_count ?? 0);
  const headers = ["Rank", "Issuer", "Theme share", "Classified", "In theme (m)", "Consolidated (m)", "Segments", "Period", "Confidence", "Status"];

  return (
    <section aria-labelledby="themes-heading" className="space-y-6 sm:space-y-8">
      <div className="flex flex-col gap-3 sm:flex-row sm:flex-wrap sm:items-start sm:justify-between">
        <div className="min-w-0">
          <h1 id="themes-heading" className="text-2xl font-bold tracking-tight text-white sm:text-3xl">Theme purity</h1>
          <p className="mt-1.5 text-sm text-muted-foreground">Revenue share per theme over consolidated revenue from <code className="rounded bg-card px-1 text-accent-hover">mart.issuer_theme_purity</code>.</p>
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
      {unvisitedCount > 0 && (
        <p role="note" data-testid="themes-unvisited-notice" className="rounded-xl border border-amber-400/40 bg-amber-400/10 px-4 py-2.5 text-xs text-amber-300">
          Unvisited theme rows (no segment partition): <strong className="font-mono">{unvisitedCount}</strong>
        </p>
      )}
      {groups.length === 0 && !error ? (
        <p className="rounded-2xl border border-border bg-card p-5 text-sm text-muted-foreground">No theme purity materialized yet.</p>
      ) : (
        groups.map((group) => {
          const allRows = group.rows ?? [];
          const totalPages = Math.max(1, Math.ceil(allRows.length / THEMES_PAGE_SIZE));
          const safePage = Math.min(currentPage, totalPages);
          const start = (safePage - 1) * THEMES_PAGE_SIZE;
          const visibleRows = allRows.slice(start, start + THEMES_PAGE_SIZE);
          return (
            <div key={group.theme_id} className="space-y-3">
              <div>
                <h2 className="text-lg font-semibold text-white">{group.theme}</h2>
                <p className="text-xs text-muted-foreground">
                  Definition {group.definition_version} (<span className="font-mono" title={group.definition_sha256}>{formatShortSha(group.definition_sha256)}</span>) · run {group.run_id} · cutoff {group.cutoff}
                </p>
              </div>
              <ResearchTable
                caption={`Issuers ranked by ${group.theme}`}
                headers={headers}
                filterPlaceholder={`Filter company in ${group.theme}…`}
              >
                {visibleRows.map((row, index) => (
                  <tr key={row.issuer_id} className="border-t border-border/70">
                    <td className="px-4 py-3 font-mono">{row.theme_share === null ? "—" : start + index + 1}</td>
                    <th scope="row" className="px-4 py-3 font-medium">
                      <Link href={`/research/entities/${encodeURIComponent(row.issuer_id)}`} className="text-accent-hover hover:underline" title={row.issuer_id}>{row.label}</Link>
                    </th>
                    <td className="px-4 py-3 tabular-nums font-medium">{row.theme_share === null ? <span className="text-muted-foreground">refused</span> : formatCell(formatPercentFromFraction(row.theme_share))}</td>
                    <td className="px-4 py-3 tabular-nums">{formatCell(formatPercentFromFraction(classifiedShare(row)))}</td>
                    <td className="px-4 py-3 tabular-nums">{millions(row.in_theme_revenue)}</td>
                    <td className="px-4 py-3 tabular-nums">{millions(row.consolidated_revenue)}</td>
                    <td className="px-4 py-3 tabular-nums">{formatCell(row.segments)}</td>
                    <td className="px-4 py-3 font-mono text-xs">{row.period_end}</td>
                    <td className="px-4 py-3 tabular-nums"><ConfidenceBadge confidence={row.confidence} /></td>
                    <td className="px-4 py-3 text-xs">
                      <AvailabilityBadge status={row.availability_status} />
                      {row.source_evidence_status && (
                        <div className="mt-1 font-mono text-[10px] text-muted-foreground">
                          {row.source_evidence_status}
                        </div>
                      )}
                      <ReasonCodesPills codes={row.reason_codes} />
                    </td>
                  </tr>
                ))}
              </ResearchTable>
              {totalPages > 1 && (
                <nav aria-label={`${group.theme} pagination`} className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground" data-testid="themes-pagination">
                  <span>Showing {start + 1}–{start + visibleRows.length} of {allRows.length} (page {safePage} / {totalPages})</span>
                  <div className="flex gap-2">
                    {safePage > 1 && <Link href={`/research/themes?page=${safePage - 1}`} className="inline-flex min-h-[40px] items-center rounded-xl border border-border bg-card px-4 py-2 font-medium text-gray-200 hover:border-accent hover:text-white active:opacity-80 sm:min-h-0 sm:px-3 sm:py-1.5">Prev</Link>}
                    {safePage < totalPages && <Link href={`/research/themes?page=${safePage + 1}`} className="inline-flex min-h-[40px] items-center rounded-xl border border-border bg-card px-4 py-2 font-medium text-gray-200 hover:border-accent hover:text-white active:opacity-80 sm:min-h-0 sm:px-3 sm:py-1.5">Next</Link>}
                  </div>
                </nav>
              )}
            </div>
          );
        })
      )}
    </section>
  );
}
