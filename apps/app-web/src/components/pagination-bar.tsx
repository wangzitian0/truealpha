import Link from "next/link";

const PAGE_SIZES = [25, 50, 100] as const;

export function buildRankingsPageHref({
  universe,
  convention,
  factorKey,
  sortDir,
  q,
  page,
  pageSize,
  cutoff,
}: {
  universe: string;
  convention: string;
  factorKey?: string;
  sortDir?: string;
  q?: string;
  page: number;
  pageSize: number;
  cutoff?: string;
}): string {
  const sp = new URLSearchParams();
  sp.set("universe", universe);
  if (convention && convention !== "historical_cagr") sp.set("convention", convention);
  if (factorKey && factorKey !== "strategy_rank") sp.set("factor_key", factorKey);
  if (sortDir) sp.set("sort_dir", sortDir);
  if (q) sp.set("q", q);
  if (page > 1) sp.set("page", String(page));
  if (pageSize !== 25) sp.set("page_size", String(pageSize));
  if (cutoff) sp.set("cutoff", cutoff);
  return `/research/rankings?${sp.toString()}`;
}

export function PaginationBar({
  total,
  page,
  pageSize,
  universe,
  convention,
  factorKey,
  sortDir,
  q,
  cutoff,
  compact = false,
}: {
  total: number;
  page: number;
  pageSize: number;
  universe: string;
  convention: string;
  factorKey: string;
  sortDir: string;
  q?: string;
  cutoff?: string;
  compact?: boolean;
}) {
  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const safePage = Math.max(1, Math.min(page, totalPages));
  const startIdx = total === 0 ? 0 : (safePage - 1) * pageSize + 1;
  const endIdx = Math.min(total, safePage * pageSize);

  const linkCls = (enabled: boolean) =>
    enabled
      ? "inline-flex min-h-[38px] items-center justify-center rounded-xl border border-border bg-card/90 px-3 py-1.5 text-xs font-medium text-gray-200 transition hover:border-accent hover:text-white active:bg-card-elevated sm:min-h-[32px]"
      : "inline-flex min-h-[38px] items-center justify-center rounded-xl border border-border/50 bg-card/40 px-3 py-1.5 text-xs font-medium text-muted-foreground/60 cursor-not-allowed sm:min-h-[32px]";

  const baseParams = { universe, convention, factorKey, sortDir, q, pageSize, cutoff };

  return (
    <nav
      aria-label="Rankings pagination"
      data-testid="rankings-pagination"
      className={`flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-border/80 bg-card/85 px-3 py-2 text-xs ${
        compact ? "" : "sm:px-4"
      }`}
    >
      <div className="flex items-center gap-2 font-mono text-[11px] text-muted-foreground tabular-nums">
        <span>
          <strong className="font-semibold text-white">{startIdx}–{endIdx}</strong> of {total.toLocaleString("en-US")}
        </span>
        <span className="hidden sm:inline">·</span>
        <span className="hidden sm:inline">
          Page {safePage}/{totalPages}
        </span>
      </div>

      <div className="flex items-center gap-1.5">
        {safePage > 1 ? (
          <Link href={buildRankingsPageHref({ ...baseParams, page: safePage - 1 })} prefetch={false} className={linkCls(true)}>
            ← Prev
          </Link>
        ) : (
          <span className={linkCls(false)} aria-disabled="true">← Prev</span>
        )}
        <span className="px-1.5 font-mono text-[11px] text-gray-300 tabular-nums sm:hidden">
          {safePage}/{totalPages}
        </span>
        {safePage < totalPages ? (
          <Link href={buildRankingsPageHref({ ...baseParams, page: safePage + 1 })} prefetch={false} className={linkCls(true)}>
            Next →
          </Link>
        ) : (
          <span className={linkCls(false)} aria-disabled="true">Next →</span>
        )}
      </div>

      {!compact && (
        <div className="hidden items-center gap-1 sm:flex" role="group" aria-label="Rows per page">
          <span className="mr-1 text-[10px] uppercase tracking-wide text-muted-foreground">Rows</span>
          {PAGE_SIZES.map((sz) => {
            const active = sz === pageSize;
            return (
              <Link
                key={sz}
                href={buildRankingsPageHref({ ...baseParams, page: 1, pageSize: sz })}
                prefetch={false}
                className={
                  active
                    ? "rounded-lg bg-accent/20 px-2 py-1 font-mono text-[11px] font-semibold text-white ring-1 ring-inset ring-accent/50"
                    : "rounded-lg px-2 py-1 font-mono text-[11px] text-muted-foreground hover:bg-card-elevated hover:text-white"
                }
              >
                {sz}
              </Link>
            );
          })}
        </div>
      )}
    </nav>
  );
}
