import Link from "next/link";
import { api } from "@/client/api";
import { formatCell, formatNumberMagnitude, formatRatio, formatSignedRatio, formatTierLabel, formatUsdMagnitude, signColor } from "@/client/format";
import { PEG_CONVENTION_LABELS, type PegGrowthConvention, valuationBasisLabel } from "@/client/strategy";
import { CardExportButton } from "@/components/card-export-button";
import { ClaimCeilingBanner } from "@/components/claim-ceiling";
import { formatFactorValue } from "@/components/factor-format";
import { FactorTreePicker, PegConventionMenu } from "@/components/factor-tree-picker";
import { HeadFreshnessBadge } from "@/components/head-freshness-badge";
import { IconChevronRight, IconSearch } from "@/components/icons";
import { compactReasonLabel, confidenceDotClass, formatSignedPercent, gapPillClass, splitIssuerLabel } from "@/components/label-utils";
import { PaginationBar, buildRankingsPageHref } from "@/components/pagination-bar";
import { PanelNodeTd } from "@/components/panel-node-cell";
import { ProvenanceCell } from "@/components/provenance-cell";
import { AvailabilityBadge, ConfidenceBadge, ReadStateNotice } from "@/components/read-state";
import { ResearchTable } from "@/components/research-table";
import { UNIVERSES, isHeadScheduledFromContract } from "@/contracts/environmentContract.generated";
import { universesWithRole } from "@/contracts/universes";
import { loadAuthed } from "../../_load";

export const dynamic = "force-dynamic";

const ALLOWED_PAGE_SIZES = new Set([25, 50, 100]);

const pill = (active: boolean) =>
  active
    ? "whitespace-nowrap rounded-lg bg-accent/20 px-2.5 py-1 font-semibold text-white ring-1 ring-inset ring-accent/50 transition"
    : "whitespace-nowrap rounded-lg px-2.5 py-1 font-medium text-muted-foreground transition hover:bg-card-elevated hover:text-white active:opacity-80";

export default async function RankingsPage({
  searchParams,
}: {
  searchParams: Promise<{
    cutoff?: string;
    convention?: string;
    universe?: string;
    factor_key?: string;
    sort_dir?: string;
    q?: string;
    page?: string;
    page_size?: string;
  }>;
}) {
  const params = await searchParams;
  const convention: PegGrowthConvention =
    params.convention === "consensus" || params.convention === "guidance" || params.convention === "geometric_cagr"
      ? params.convention
      : "historical_cagr";
  const strategyUniverses = UNIVERSES.filter(
    (u) => u.roles.includes("strategy") && isHeadScheduledFromContract(u.id_prefix, process.env.ENVIRONMENT),
  ).map((u) => u.key);
  const universes =
    strategyUniverses.length > 0
      ? strategyUniverses
      : UNIVERSES.filter((u) => !u.roles.includes("sentinel") && u.scheduled_somewhere).map((u) => u.key);
  const universe = params.universe || universesWithRole("strategy")[0] || universes[0] || "all";
  const factorKey = params.factor_key?.trim() || "strategy_rank";
  const sortDir = params.sort_dir === "asc" || params.sort_dir === "desc" ? params.sort_dir : undefined;
  const query = params.q?.trim() || "";
  const parsedSize = Number(params.page_size);
  const pageSize = ALLOWED_PAGE_SIZES.has(parsedSize) ? parsedSize : 25;
  const parsedPage = Number(params.page);
  const page = Number.isInteger(parsedPage) && parsedPage > 0 ? parsedPage : 1;
  const offset = (page - 1) * pageSize;

  const { data, error, principal } = await loadAuthed("/research/rankings", (opts) =>
    api.getRankings(
      {
        cutoff: params.cutoff,
        universe,
        convention,
        factor_key: params.factor_key || undefined,
        sort_dir: sortDir,
        q: query || undefined,
        offset,
        limit: pageSize,
      },
      opts,
    ),
  );

  const rows = data?.rows ?? [];
  const total = data?.total ?? rows.length;
  const activeFactorKey = data?.factor_key || factorKey;
  const activeFactorLabel = data?.factor_label || activeFactorKey.replace(/_/g, " ");
  const activeFactorValueKind = data?.factor_value_kind || "percentage";
  const activeSortDir = data?.sort_dir || sortDir || "asc";
  const isStrategyRank = activeFactorKey === "strategy_rank" || activeFactorKey === "rank";
  const showActiveFactorCol = !isStrategyRank && activeFactorKey !== "valuation_gap";
  const basisLabel = valuationBasisLabel(rows.find((r) => r.valuation_basis)?.valuation_basis);
  const headers = [
    "Rank",
    "Issuer",
    ...(showActiveFactorCol ? [activeFactorLabel] : []),
    "Tier",
    "Current P/S",
    `Current ${basisLabel}`,
    `Target ${basisLabel}`,
    `Valuation gap (${basisLabel})`,
    "GPPE (uniform)",
    "GPPE (banking)",
    "GPPE (opfin)",
    "Employees",
    `PEG (${PEG_CONVENTION_LABELS[convention]})`,
    "PEG rank",
    "Confidence",
    "Availability",
    "Inputs",
  ];

  const resetSearchHref = buildRankingsPageHref({
    universe,
    convention,
    factorKey: activeFactorKey,
    sortDir: activeSortDir,
    page: 1,
    pageSize,
    cutoff: params.cutoff,
  });

  return (
    <section aria-labelledby="rankings-heading" className="space-y-2.5 sm:space-y-3.5">
      <div className="flex items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <h1 id="rankings-heading" className="text-xl font-bold tracking-tight text-white sm:text-2xl">Rankings</h1>
          {data?.available && (
            <HeadFreshnessBadge
              ageHours={data.head_age_hours}
              limitHours={data.head_limit_hours}
              freshness={data.head_freshness}
              cutoffAt={data.cutoff_at}
              governed={data.governed}
            />
          )}
        </div>
        <CardExportButton
          cutoff={data?.cutoff_at ?? undefined}
          convention={convention}
          universe={universe}
          isAdmin={principal?.principalKind === "administrator"}
        />
      </div>

      <ClaimCeilingBanner reviewState={data?.review_state} definitionVersion={data?.definition_version} />

      {/* 3D Control Toolbar: Universe, Factor Taxonomy Tree Picker, PEG Convention, Full-Universe Search */}
      <div className="space-y-2 rounded-2xl border border-border/80 bg-card/85 p-2.5 sm:p-3">
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
          <div className="ios-segmented shrink-0" role="group" aria-label="Universe">
            {universes.map((u) => (
              <Link
                key={u}
                prefetch={false}
                href={buildRankingsPageHref({
                  universe: u,
                  convention,
                  factorKey: activeFactorKey,
                  sortDir: activeSortDir,
                  q: query || undefined,
                  page: 1,
                  pageSize,
                  cutoff: params.cutoff,
                })}
                className={pill(u === universe)}
              >
                {u}
              </Link>
            ))}
          </div>

          <div className="flex items-center gap-1.5">
            <PegConventionMenu
              convention={convention}
              universe={universe}
              factorKey={activeFactorKey}
              sortDir={activeSortDir}
              q={query || undefined}
              pageSize={pageSize}
              cutoff={params.cutoff}
            />
            <Link
              href="/research/trace"
              prefetch={false}
              className="hidden min-h-[34px] items-center rounded-xl border border-border/90 bg-background/60 px-2.5 py-1.5 text-[11px] font-medium text-gray-300 transition hover:border-accent hover:text-white sm:inline-flex"
            >
              Raw Lineage →
            </Link>
          </div>
        </div>

        <div className="flex flex-col gap-2 lg:flex-row lg:items-center lg:justify-between">
          <FactorTreePicker
            catalog={data?.factor_catalog ?? []}
            activeFactorKey={activeFactorKey}
            activeFactorLabel={activeFactorLabel}
            sortDir={activeSortDir}
            universe={universe}
            convention={convention}
            q={query || undefined}
            pageSize={pageSize}
            cutoff={params.cutoff}
          />

          <form method="get" action="/research/rankings" className="flex w-full items-center gap-1.5 lg:w-72">
            <input type="hidden" name="universe" value={universe} />
            {convention !== "historical_cagr" && <input type="hidden" name="convention" value={convention} />}
            {!isStrategyRank && <input type="hidden" name="factor_key" value={activeFactorKey} />}
            {activeSortDir && <input type="hidden" name="sort_dir" value={activeSortDir} />}
            {pageSize !== 25 && <input type="hidden" name="page_size" value={String(pageSize)} />}
            {params.cutoff && <input type="hidden" name="cutoff" value={params.cutoff} />}
            <div className="relative flex min-w-0 flex-1 items-center">
              <IconSearch className="pointer-events-none absolute left-2.5 h-3.5 w-3.5 text-muted-foreground" />
              <input
                type="search"
                name="q"
                defaultValue={query}
                placeholder={`Search all ${total || ""} issuers…`}
                aria-label="Search issuers across universe"
                className="min-h-[38px] w-full rounded-xl border border-border bg-background/80 py-1 pl-8 pr-2 text-base text-white placeholder:text-muted-foreground focus:border-accent sm:min-h-[34px] sm:text-xs"
              />
            </div>
            <button
              type="submit"
              className="min-h-[38px] shrink-0 rounded-xl border border-border bg-card-elevated px-3 py-1 text-xs font-medium text-gray-200 transition hover:border-accent hover:text-white sm:min-h-[34px]"
            >
              Find
            </button>
            {query && (
              <Link
                href={resetSearchHref}
                prefetch={false}
                className="inline-flex min-h-[38px] shrink-0 items-center rounded-xl border border-border/70 px-2 py-1 text-[11px] text-muted-foreground hover:text-white sm:min-h-[34px]"
              >
                Clear
              </Link>
            )}
          </form>
        </div>
      </div>

      {error && <ReadStateNotice state={{ kind: "error", message: error }} />}
      {data && !data.available && <ReadStateNotice state={{ kind: "unavailable", reason: data.reason ?? "unavailable" }} />}
      {data?.available && rows.length === 0 && <ReadStateNotice state={{ kind: "empty" }} />}

      {data?.available && rows.length > 0 && (
        <>
          <PaginationBar
            total={total}
            page={page}
            pageSize={pageSize}
            universe={universe}
            convention={convention}
            factorKey={activeFactorKey}
            sortDir={activeSortDir}
            q={query || undefined}
            cutoff={params.cutoff}
          />

          {/* Mobile paginated high-density comparison list */}
          <div className="divide-y divide-border/60 overflow-hidden rounded-2xl border border-border/80 bg-card/95 md:hidden">
            {rows.map((row, idx) => {
              const { ticker, company } = splitIssuerLabel(row.label);
              const tier = formatTierLabel(row.tier);
              const conf = confidenceDotClass(row.confidence);
              const gapText = formatSignedPercent(row.valuation_gap);
              const curMult = formatRatio(row.current_multiple);
              const tgtMult = formatRatio(row.target_multiple);
              const activeVal = showActiveFactorCol
                ? formatFactorValue(row.active_factor?.value ?? null, activeFactorValueKind, activeFactorKey)
                : gapText;
              const pegDisplay =
                row.peg != null
                  ? formatRatio(row.peg)
                  : (row.peg_reason_codes?.length ?? 0) > 0
                    ? compactReasonLabel(row.peg_reason_codes)
                    : convention === "historical_cagr"
                      ? "—"
                      : "unsourced";
              const displayRank = isStrategyRank ? (row.rank ?? "—") : offset + idx + 1;
              return (
                <Link
                  key={row.issuer_id}
                  href={`/research/entities/${encodeURIComponent(row.issuer_id)}`}
                  prefetch={false}
                  className="flex min-h-[70px] items-center justify-between gap-2 px-3 py-2.5 transition active:bg-card-elevated"
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1.5">
                      <span className="font-mono text-[11px] font-medium text-muted-foreground tabular-nums">
                        #{displayRank}
                      </span>
                      <span className="truncate text-[15px] font-bold text-white">{ticker}</span>
                      {tier && (
                        <span className="shrink-0 rounded bg-muted px-1.5 py-0.5 text-[9px] font-medium uppercase tracking-wide text-gray-300">
                          {tier}
                        </span>
                      )}
                    </div>
                    <div className="mt-0.5 truncate text-[11px] text-muted-foreground">
                      {company || ticker}
                    </div>
                  </div>

                  <div className="shrink-0 text-right font-mono">
                    <div className="text-[11px] text-gray-200 tabular-nums">
                      {curMult ?? "—"}x → {tgtMult ?? "—"}x
                    </div>
                    <div className="mt-0.5 text-[10px] text-muted-foreground tabular-nums">
                      PEG {pegDisplay}
                    </div>
                  </div>

                  <div className="flex shrink-0 items-center gap-1.5">
                    <div className="flex flex-col items-end gap-1">
                      {showActiveFactorCol ? (
                        <span className="min-w-[66px] rounded-lg bg-accent/15 px-1.5 py-0.5 text-center font-mono text-xs font-bold tabular-nums text-white ring-1 ring-inset ring-accent/40">
                          {activeVal}
                        </span>
                      ) : (
                        <span className={`min-w-[58px] rounded-lg px-1.5 py-0.5 text-center font-mono text-xs font-bold tabular-nums ${gapPillClass(row.valuation_gap)}`}>
                          {gapText}
                        </span>
                      )}
                      <span className="inline-flex items-center gap-1 font-mono text-[9px] text-muted-foreground">
                        <span aria-hidden="true" className={`h-1.5 w-1.5 rounded-full ${conf.className}`} />
                        <span>{formatRatio(row.confidence) ?? "—"}</span>
                      </span>
                    </div>
                    <IconChevronRight className="h-3.5 w-3.5 text-muted-foreground/70" />
                  </div>
                </Link>
              );
            })}
          </div>

          {/* Desktop paginated full research workbench table */}
          <div className="hidden md:block">
            <ResearchTable
              caption={`Valuation rankings at ${data.cutoff_at ?? ""}`}
              headers={headers}
            >
              {rows.map((row, idx) => {
                const c = "px-4 py-3";
                const traceNodeHref = `/research/trace?issuer_id=${encodeURIComponent(row.issuer_id)}&node_key=${encodeURIComponent(activeFactorKey)}`;
                return (
                  <tr key={row.issuer_id} className="border-t border-border/70">
                    <td className={`${c} font-mono tabular-nums`}>
                      {isStrategyRank ? formatCell(row.rank) : offset + idx + 1}
                    </td>
                    <th scope="row" className={`${c} font-medium`}>
                      <Link
                        href={`/research/entities/${encodeURIComponent(row.issuer_id)}`}
                        prefetch={false}
                        className="text-accent-hover hover:underline"
                        title={row.issuer_id}
                      >
                        {row.label}
                      </Link>
                    </th>
                    {showActiveFactorCol && (
                      <td className={`${c} bg-accent/5 font-mono font-semibold tabular-nums text-white`}>
                        <Link href={traceNodeHref} prefetch={false} className="hover:text-accent-hover hover:underline">
                          {formatFactorValue(row.active_factor?.value ?? null, activeFactorValueKind, activeFactorKey)}
                        </Link>
                      </td>
                    )}
                    <td className={c}>{formatCell(formatTierLabel(row.tier))}</td>
                    <td className={`${c} tabular-nums`}>{formatCell(formatRatio(row.current_price_to_sales))}</td>
                    <td className={`${c} tabular-nums`}>{formatCell(formatRatio(row.current_multiple))}</td>
                    <td className={`${c} tabular-nums`}>{formatCell(formatRatio(row.target_multiple))}</td>
                    <td className={`${c} tabular-nums font-medium ${signColor(row.valuation_gap)}`}>{formatCell(formatSignedRatio(row.valuation_gap))}</td>
                    <PanelNodeTd node={row.gppe_variants?.gppe_uniform_charge_v0} formatted={formatUsdMagnitude(row.gppe_variants?.gppe_uniform_charge_v0?.value ?? null)} />
                    <PanelNodeTd node={row.gppe_variants?.gppe_banking_tce_v1} formatted={formatUsdMagnitude(row.gppe_variants?.gppe_banking_tce_v1?.value ?? null)} />
                    <PanelNodeTd node={row.gppe_variants?.gppe_operating_financial_v1} formatted={formatUsdMagnitude(row.gppe_variants?.gppe_operating_financial_v1?.value ?? null)} />
                    <PanelNodeTd node={row.panel_inputs?.employees_total} formatted={formatNumberMagnitude(row.panel_inputs?.employees_total?.value ?? null)} />
                    <td className={`${c} tabular-nums`}>
                      {row.peg != null
                        ? formatCell(formatRatio(row.peg))
                        : (row.peg_reason_codes?.length ?? 0) > 0
                          ? <span className="text-xs text-muted-foreground">{row.peg_reason_codes!.join(", ")}</span>
                          : convention === "historical_cagr"
                            ? formatCell(null)
                            : "unsourced"}
                    </td>
                    <td className={`${c} tabular-nums`}>{formatCell(row.peg_rank)}</td>
                    <td className={`${c} tabular-nums`}><ConfidenceBadge confidence={row.confidence} /></td>
                    <td className={c}>
                      <AvailabilityBadge status={row.availability ?? "unavailable"} />
                      {row.source_evidence_status && (
                        <div className="mt-1 font-mono text-[10px] text-muted-foreground">
                          {row.source_evidence_status}
                        </div>
                      )}
                    </td>
                    <td className={c}><ProvenanceCell row={row} /></td>
                  </tr>
                );
              })}
            </ResearchTable>
          </div>

          <PaginationBar
            total={total}
            page={page}
            pageSize={pageSize}
            universe={universe}
            convention={convention}
            factorKey={activeFactorKey}
            sortDir={activeSortDir}
            q={query || undefined}
            cutoff={params.cutoff}
            compact
          />
        </>
      )}
    </section>
  );
}
