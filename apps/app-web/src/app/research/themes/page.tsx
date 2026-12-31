import Link from "next/link";
import { api } from "@/client/api";
import { formatCell, formatPercentFromFraction, formatRatio, formatShortSha, formatUsdMagnitude } from "@/client/format";
import { classifiedShare } from "@/client/strategy";
import { HeadFreshnessBadge } from "@/components/head-freshness-badge";
import { IconChevronRight } from "@/components/icons";
import { confidenceDotClass, splitIssuerLabel } from "@/components/label-utils";
import { MobileListShell } from "@/components/mobile-list-shell";
import { AvailabilityBadge, ConfidenceBadge, ReadStateNotice, ReasonCodesPills } from "@/components/read-state";
import { ResearchTable } from "@/components/research-table";
import { ThemesBrowser, type ThemeGroupView } from "@/components/themes-browser";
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

  const viewGroups: ThemeGroupView[] = groups.map((group) => {
    const allRows = group.rows ?? [];
    const totalPages = Math.max(1, Math.ceil(allRows.length / THEMES_PAGE_SIZE));
    const safePage = Math.min(currentPage, totalPages);
    const start = (safePage - 1) * THEMES_PAGE_SIZE;
    const visibleRows = allRows.slice(start, start + THEMES_PAGE_SIZE);

    return {
      themeId: group.theme_id,
      theme: group.theme,
      meta: `${group.definition_version} (${formatShortSha(group.definition_sha256)}) · ${group.cutoff}`,
      runId: group.run_id,
      count: allRows.length,
      mobileList: (
        <MobileListShell placeholder={`Filter ${group.theme}…`}>
          {visibleRows.map((row, index) => {
            const { ticker, company } = splitIssuerLabel(row.label);
            const shareNum = row.theme_share === null ? NaN : Number(row.theme_share);
            const pct = Number.isFinite(shareNum) ? Math.max(0, Math.min(100, Math.round(shareNum * 100))) : 0;
            const conf = confidenceDotClass(row.confidence);
            return (
              <Link
                key={row.issuer_id}
                href={`/research/entities/${encodeURIComponent(row.issuer_id)}`}
                data-filter-text={`${ticker} ${company}`}
                className="flex min-h-[72px] items-center justify-between gap-2.5 px-3.5 py-2.5 transition active:bg-card-elevated"
              >
                <div className="min-w-0 flex-1 space-y-1">
                  <div className="flex items-center gap-1.5">
                    <span className="font-mono text-[11px] text-muted-foreground tabular-nums">
                      #{row.theme_share === null ? "—" : start + index + 1}
                    </span>
                    <span className="truncate text-[15px] font-bold text-white">{ticker}</span>
                    <span className="truncate text-[11px] text-muted-foreground">{company}</span>
                  </div>
                  <div className="flex items-center gap-2">
                    <div className="h-1.5 w-16 shrink-0 overflow-hidden rounded-full bg-muted">
                      <div className="h-full rounded-full bg-accent" style={{ width: `${pct}%` }} />
                    </div>
                    <span className="truncate whitespace-nowrap font-mono text-[10px] text-muted-foreground tabular-nums">
                      {formatCell(formatUsdMagnitude(row.in_theme_revenue))} / {formatCell(formatUsdMagnitude(row.consolidated_revenue))} · {formatCell(row.segments)} seg
                    </span>
                  </div>
                </div>
                <div className="flex shrink-0 items-center gap-1.5">
                  <div className="text-right font-mono">
                    <div className="text-sm font-bold text-accent-hover tabular-nums">
                      {row.theme_share === null ? <span className="text-xs text-muted-foreground">refused</span> : formatCell(formatPercentFromFraction(row.theme_share))}
                    </div>
                    <span className="inline-flex items-center gap-1 text-[9px] text-muted-foreground">
                      <span aria-hidden="true" className={`h-1.5 w-1.5 rounded-full ${conf.className}`} />
                      <span>{formatRatio(row.confidence) ?? "—"}</span>
                    </span>
                  </div>
                  <IconChevronRight className="h-3.5 w-3.5 text-muted-foreground/70" />
                </div>
              </Link>
            );
          })}
        </MobileListShell>
      ),
      desktopTable: (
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
      ),
      pagination: totalPages > 1 ? (
        <nav aria-label={`${group.theme} pagination`} className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground" data-testid="themes-pagination">
          <span>Showing {start + 1}–{start + visibleRows.length} of {allRows.length} (page {safePage} / {totalPages})</span>
          <div className="flex gap-2">
            {safePage > 1 && <Link href={`/research/themes?page=${safePage - 1}`} className="inline-flex min-h-[38px] items-center rounded-xl border border-border bg-card px-3.5 py-1.5 font-medium text-gray-200 hover:border-accent hover:text-white active:opacity-80 sm:min-h-0">Prev</Link>}
            {safePage < totalPages && <Link href={`/research/themes?page=${safePage + 1}`} className="inline-flex min-h-[38px] items-center rounded-xl border border-border bg-card px-3.5 py-1.5 font-medium text-gray-200 hover:border-accent hover:text-white active:opacity-80 sm:min-h-0">Next</Link>}
          </div>
        </nav>
      ) : null,
    };
  });

  return (
    <section aria-labelledby="themes-heading" className="space-y-3 sm:space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <h1 id="themes-heading" className="text-xl font-bold tracking-tight text-white sm:text-2xl">Themes</h1>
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
      </div>
      {error && <ReadStateNotice state={{ kind: "error", message: error }} />}
      {unvisitedCount > 0 && (
        <p role="note" data-testid="themes-unvisited-notice" className="rounded-lg border border-amber-400/35 bg-amber-400/10 px-3 py-1.5 text-[11px] text-amber-300">
          Unvisited theme rows (no segment partition): <strong className="font-mono">{unvisitedCount}</strong>
        </p>
      )}
      {groups.length === 0 && !error ? (
        <p className="rounded-2xl border border-border bg-card p-5 text-sm text-muted-foreground">No theme purity materialized yet.</p>
      ) : (
        <ThemesBrowser groups={viewGroups} />
      )}
    </section>
  );
}
