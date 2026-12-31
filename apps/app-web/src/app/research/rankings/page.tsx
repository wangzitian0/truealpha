import Link from "next/link";
import { api } from "@/client/api";
import { formatCell, formatNumberMagnitude, formatRatio, formatSignedRatio, formatTierLabel, formatUsdMagnitude, signColor } from "@/client/format";
import { PEG_CONVENTION_LABELS, PEG_GROWTH_CONVENTIONS, type PegGrowthConvention, valuationBasisLabel } from "@/client/strategy";
import { CardExportButton } from "@/components/card-export-button";
import { ClaimCeilingBanner } from "@/components/claim-ceiling";
import { HeadFreshnessBadge } from "@/components/head-freshness-badge";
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
    ? "whitespace-nowrap rounded-lg bg-accent/20 px-3 py-1.5 font-semibold text-white ring-1 ring-inset ring-accent/50 transition"
    : "whitespace-nowrap rounded-lg px-3 py-1.5 font-medium text-muted-foreground transition hover:bg-card-elevated hover:text-white active:opacity-80";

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
    <section aria-labelledby="rankings-heading" className="space-y-5 sm:space-y-6">
      <div className="flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between">
        <div className="min-w-0">
          <h1 id="rankings-heading" className="text-2xl font-bold tracking-tight text-white sm:text-3xl">Valuation rankings</h1>
          <p className="mt-1 text-sm text-muted-foreground">Governed strategy rankings served from OpenAPI <code className="text-accent-hover">/api/v1/strategy/rankings</code>.</p>
        </div>
        <div className="flex flex-col items-start gap-2.5 sm:flex-row sm:flex-wrap sm:items-center lg:flex-col lg:items-end">
          {data?.available && (
            <HeadFreshnessBadge
              ageHours={data.head_age_hours}
              limitHours={data.head_limit_hours}
              freshness={data.head_freshness}
              cutoffAt={data.cutoff_at}
              governed={data.governed}
            />
          )}
          <CardExportButton
            cutoff={data?.cutoff_at ?? undefined}
            convention={convention}
            universe={universe}
            isAdmin={principal?.principalKind === "administrator"}
          />
        </div>
      </div>

      <div className="flex flex-col gap-2.5 text-xs sm:flex-row sm:flex-wrap sm:items-center sm:gap-3">
        <div className="ios-segmented max-w-full overflow-x-auto no-scrollbar" role="group" aria-label="Universe">
          {universes.map((u) => (
            <Link key={u} href={`/research/rankings?universe=${encodeURIComponent(u)}${convention !== "historical_cagr" ? `&convention=${convention}` : ""}`} className={pill(u === universe)}>{u}</Link>
          ))}
        </div>
        <div className="ios-segmented max-w-full overflow-x-auto no-scrollbar" role="group" aria-label="PEG growth convention">
          {PEG_GROWTH_CONVENTIONS.map((c) => (
            <Link key={c} href={`/research/rankings?universe=${encodeURIComponent(universe)}&convention=${c}`} className={pill(c === convention)}>{PEG_CONVENTION_LABELS[c]}</Link>
          ))}
        </div>
      </div>

      <ClaimCeilingBanner reviewState={data?.review_state} definitionVersion={data?.definition_version} />
      {error && <ReadStateNotice state={{ kind: "error", message: error }} />}
      {data && !data.available && <ReadStateNotice state={{ kind: "unavailable", reason: data.reason ?? "unavailable" }} />}
      {data?.available && rows.length === 0 && <ReadStateNotice state={{ kind: "empty" }} />}
      {data?.available && rows.length > 0 && (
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
      )}
    </section>
  );
}
