import Link from "next/link";
import { api } from "@/client/api";
import { formatCell, formatNumberMagnitude, formatRatio, formatSignedRatio, formatTierLabel, formatUsdMagnitude, signColor } from "@/client/format";
import { PEG_CONVENTION_LABELS, PEG_GROWTH_CONVENTIONS, type PegGrowthConvention, valuationBasisLabel } from "@/client/strategy";
import { CardExportButton } from "@/components/card-export-button";
import { ClaimCeilingBanner } from "@/components/claim-ceiling";
import { HeadFreshnessBadge } from "@/components/head-freshness-badge";
import { IconChevronDown, IconChevronRight } from "@/components/icons";
import { compactReasonLabel, confidenceDotClass, formatSignedPercent, gapPillClass, shortPegConvention, splitIssuerLabel } from "@/components/label-utils";
import { MobileListShell } from "@/components/mobile-list-shell";
import { PanelNodeTd } from "@/components/panel-node-cell";
import { ProvenanceCell } from "@/components/provenance-cell";
import { AvailabilityBadge, ConfidenceBadge, ReadStateNotice } from "@/components/read-state";
import { ResearchTable } from "@/components/research-table";
import { UNIVERSES, isHeadScheduledFromContract } from "@/contracts/environmentContract.generated";
import { universesWithRole } from "@/contracts/universes";
import { loadAuthed } from "../../_load";

export const dynamic = "force-dynamic";

const pill = (active: boolean) =>
  active
    ? "whitespace-nowrap rounded-lg bg-accent/20 px-2.5 py-1 font-semibold text-white ring-1 ring-inset ring-accent/50 transition"
    : "whitespace-nowrap rounded-lg px-2.5 py-1 font-medium text-muted-foreground transition hover:bg-card-elevated hover:text-white active:opacity-80";

export default async function RankingsPage({ searchParams }: { searchParams: Promise<{ cutoff?: string; convention?: string; universe?: string }> }) {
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
  const { data, error, principal } = await loadAuthed("/research/rankings", (opts) => api.getRankings({ cutoff: params.cutoff, universe, convention }, opts));
  const rows = data?.rows ?? [];
  const basisLabel = valuationBasisLabel(rows.find((r) => r.valuation_basis)?.valuation_basis);
  const headers = ["Rank", "Issuer", "Tier", "Current P/S", `Current ${basisLabel}`, `Target ${basisLabel}`, `Valuation gap (${basisLabel})`, "GPPE (uniform)", "GPPE (banking)", "GPPE (opfin)", "Employees", `PEG (${PEG_CONVENTION_LABELS[convention]})`, "PEG rank", "Confidence", "Availability", "Inputs"];

  return (
    <section aria-labelledby="rankings-heading" className="space-y-2.5 sm:space-y-4">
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

      <div className="flex items-center justify-between gap-2 text-xs">
        <div className="ios-segmented shrink-0" role="group" aria-label="Universe">
          {universes.map((u) => (
            <Link
              key={u}
              href={`/research/rankings?universe=${encodeURIComponent(u)}${convention !== "historical_cagr" ? `&convention=${convention}` : ""}`}
              className={pill(u === universe)}
            >
              {u}
            </Link>
          ))}
        </div>

        {/* Mobile compact PEG selector (no horizontal clipping) */}
        <details className="relative sm:hidden">
          <summary className="inline-flex min-h-[36px] cursor-pointer list-none items-center gap-1 rounded-xl border border-border/90 bg-card/90 px-2.5 py-1 font-medium text-gray-200 select-none active:bg-card-elevated">
            <span className="text-muted-foreground">PEG:</span>
            <span className="font-semibold text-white">{shortPegConvention(convention)}</span>
            <IconChevronDown className="h-3.5 w-3.5 text-muted-foreground" />
          </summary>
          <div className="absolute right-0 z-30 mt-1.5 w-44 rounded-xl border border-border bg-[#151a2b]/98 p-1 shadow-xl shadow-black/70 backdrop-blur-xl">
            {PEG_GROWTH_CONVENTIONS.map((c) => (
              <Link
                key={c}
                href={`/research/rankings?universe=${encodeURIComponent(universe)}&convention=${c}`}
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

        {/* Desktop inline segmented PEG selector */}
        <div className="ios-segmented hidden overflow-x-auto no-scrollbar sm:inline-flex" role="group" aria-label="PEG growth convention">
          {PEG_GROWTH_CONVENTIONS.map((c) => (
            <Link key={c} href={`/research/rankings?universe=${encodeURIComponent(universe)}&convention=${c}`} className={pill(c === convention)}>
              {PEG_CONVENTION_LABELS[c]}
            </Link>
          ))}
        </div>
      </div>

      {error && <ReadStateNotice state={{ kind: "error", message: error }} />}
      {data && !data.available && <ReadStateNotice state={{ kind: "unavailable", reason: data.reason ?? "unavailable" }} />}
      {data?.available && rows.length === 0 && <ReadStateNotice state={{ kind: "empty" }} />}

      {data?.available && rows.length > 0 && (
        <>
          {/* Mobile high-density comparison list (~72px/row => 6+ rows visible on Screen 1) */}
          <div className="md:hidden">
            <MobileListShell placeholder="Filter ticker or company…">
              {rows.map((row) => {
                const { ticker, company } = splitIssuerLabel(row.label);
                const tier = formatTierLabel(row.tier);
                const conf = confidenceDotClass(row.confidence);
                const gapText = formatSignedPercent(row.valuation_gap);
                const curMult = formatRatio(row.current_multiple);
                const tgtMult = formatRatio(row.target_multiple);
                const pegDisplay =
                  row.peg != null
                    ? formatRatio(row.peg)
                    : (row.peg_reason_codes?.length ?? 0) > 0
                      ? compactReasonLabel(row.peg_reason_codes)
                      : convention === "historical_cagr"
                        ? "—"
                        : "unsourced";
                return (
                  <Link
                    key={row.issuer_id}
                    href={`/research/entities/${encodeURIComponent(row.issuer_id)}`}
                    data-filter-text={`${ticker} ${company} ${tier ?? ""}`}
                    className="flex min-h-[70px] items-center justify-between gap-2 px-3 py-2.5 transition active:bg-card-elevated"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5">
                        <span className="font-mono text-[11px] font-medium text-muted-foreground tabular-nums">
                          #{row.rank ?? "—"}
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
                        <span className={`min-w-[58px] rounded-lg px-1.5 py-0.5 text-center font-mono text-xs font-bold tabular-nums ${gapPillClass(row.valuation_gap)}`}>
                          {gapText}
                        </span>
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
            </MobileListShell>
          </div>

          {/* Desktop full 16-column research workbench table */}
          <div className="hidden md:block">
            <ResearchTable
              caption={`Valuation rankings at ${data.cutoff_at ?? ""}`}
              headers={headers}
              filterPlaceholder="Filter ticker, company, or tier…"
            >
              {rows.map((row) => {
                const c = "px-4 py-3";
                return (
                  <tr key={row.issuer_id} className="border-t border-border/70">
                    <td className={`${c} font-mono`}>{formatCell(row.rank)}</td>
                    <th scope="row" className={`${c} font-medium`}>
                      <Link href={`/research/entities/${encodeURIComponent(row.issuer_id)}`} className="text-accent-hover hover:underline" title={row.issuer_id}>
                        {row.label}
                      </Link>
                    </th>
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
        </>
      )}
    </section>
  );
}
