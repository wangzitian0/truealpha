import Link from "next/link";
import { api } from "@/client/api";
import { formatCell, formatCompactUtc, formatRatio, formatShortSha } from "@/client/format";
import { InPageTabs, type InPageTabItem } from "@/components/in-page-tabs";
import { ReadStateNotice } from "@/components/read-state";
import { UNIVERSES } from "@/contracts/environmentContract.generated";
import { loadAuthed } from "../../_load";
import { DataSection, DatahubFactPanels, QuestionCoverageDetails, badgeTone, safeCell } from "./fact-panels";
import { LedgerCoverageTable, type LedgerCoverageRow } from "./ledger-coverage";

export const dynamic = "force-dynamic";
const BASE_METRICS = ["listed_units", "shares_outstanding", "revenue", "gross_profit", "total_assets", "employees_total", "operating_branch", "gross_profit_per_employee", "last_close"];

function formatOracleCell(c: Record<string, unknown> | undefined): string {
  if (!c) return "no comparator";
  const compared = Number(c.compared ?? 0);
  const notComp = Number(c.not_comparable ?? 0);
  if (!Number.isFinite(compared + notComp) || compared + notComp <= 0) return "no comparator";
  const agree = Number(c.agree ?? 0);
  const disagree = Number(c.disagree ?? 0);
  const noServed = Number(c.no_served_value_count ?? 0);
  const bound = safeCell(c.wilson_95_upper_bound ?? "n/a");
  const newest = c.newest_compared_at ? ` · ${formatCompactUtc(String(c.newest_compared_at))}` : "";
  return `${compared} compared (${agree}/${disagree} disagree · nc=${notComp} no_served=${noServed} · wilson_95_upper_bound=${bound}${newest})`;
}

export default async function AdminDatahubPage() {
  const { data: stats, error } = await loadAuthed("/admin/datahub", (opts) => api.getAdminDatahub(opts), { admin: true });
  const coverage = (stats?.ledger_coverage ?? []) as unknown as LedgerCoverageRow[];
  const rawOutcomes = (stats?.oracle_outcomes ?? []) as Record<string, unknown>[];
  const questionCoverage = (stats?.question_coverage ?? []) as Record<string, unknown>[];
  const oracleDisagreements = (stats?.oracle_disagreements ?? []) as Record<string, unknown>[];
  const outputInvariants = (stats?.output_invariants ?? []) as Record<string, unknown>[];
  const capacity = (stats?.capacity ?? []) as Record<string, unknown>[];
  const llmUsage = (stats?.llm_usage ?? []) as Record<string, unknown>[];
  const captureRuns = (stats?.capture_runs ?? []) as Record<string, unknown>[];
  const dbHygiene = (stats?.db_hygiene ?? {}) as Record<string, unknown>;
  const diff = (stats?.diff ?? {}) as Record<string, unknown>;
  const zeroScanCount =
    typeof diff.zero_scan_index_count === "number"
      ? diff.zero_scan_index_count
      : Array.isArray(dbHygiene.zero_scan_indexes)
        ? dbHygiene.zero_scan_indexes.length
        : 0;
  const idleTablesCount =
    typeof diff.idle_table_count === "number"
      ? diff.idle_table_count
      : Array.isArray(dbHygiene.idle_tables)
        ? dbHygiene.idle_tables.length
        : 0;

  let qAnswered = 0;
  let qDenom = 0;
  let qNegDelta = 0;
  let qUnaligned = 0;
  for (const row of questionCoverage) {
    if (row.matches_served_head === false) qUnaligned += 1;
    const questions = ((row.payload as Record<string, unknown> | undefined)?.questions ?? {}) as Record<string, Record<string, unknown>>;
    for (const qVal of Object.values(questions)) {
      qAnswered += Number(qVal?.answered ?? 0);
      qDenom += Number(qVal?.denominator ?? 0);
      const chg = Number((qVal?.change as Record<string, unknown> | undefined)?.answered ?? 0);
      if (chg < 0) qNegDelta += 1;
    }
  }
  const totalCompared = rawOutcomes.reduce((s, r) => s + Number(r.compared ?? 0), 0);
  const totalAgree = rawOutcomes.reduce((s, r) => s + Number(r.agree ?? 0), 0);
  const agreePct = totalCompared > 0 ? formatRatio((totalAgree * 100) / totalCompared) : "—";
  const invSummary = (stats?.output_invariant_summary ?? null) as Record<string, number> | null;
  const criticalRows = outputInvariants.filter((r) => r.kind === "critical" || r.kind === "hard");
  const factRows = outputInvariants.filter((r) => r.kind !== "critical" && r.kind !== "hard");
  const criticalViolations =
    invSummary && typeof invSummary.critical_violations === "number"
      ? invSummary.critical_violations
      : criticalRows.reduce((s, r) => s + Number(r.violation_count ?? 0), 0);
  const factViolations =
    invSummary && typeof invSummary.fact_violations === "number"
      ? invSummary.fact_violations
      : factRows.reduce((s, r) => s + Number(r.violation_count ?? 0), 0);
  const criticalHeld =
    invSummary && typeof invSummary.critical_held === "number"
      ? invSummary.critical_held
      : criticalRows.filter((r) => Number(r.violation_count ?? 0) === 0).length;
  const criticalTotal =
    invSummary && typeof invSummary.critical_total === "number"
      ? invSummary.critical_total
      : criticalRows.length;
  const maxQuotaPct = capacity.reduce((mx, c) => {
    const val = Number(c.utilization_pct);
    return Number.isFinite(val) && val > mx ? val : mx;
  }, 0);
  const llmCalls = llmUsage.reduce((s, u) => s + Number(u.calls ?? 0), 0);
  const llmErrors = llmUsage.reduce((s, u) => s + Number(u.error_calls ?? 0) + Number(u.refusal_calls ?? 0), 0);
  const hasFailedCapture = captureRuns.some((r) => Number(r.failed ?? 0) > 0);

  const uSet = new Set<string>();
  const extraMetrics = new Set<string>();
  for (const h of rawOutcomes) {
    const uid = String(h.universe_id ?? "");
    const field = String(h.field ?? "");
    if (uid && !uid.includes("canary")) uSet.add(uid);
    if (field && !BASE_METRICS.includes(field)) extraMetrics.add(field);
  }
  if (uSet.size === 0) for (const u of UNIVERSES) if (u.scheduled_somewhere && !u.roles.includes("sentinel")) uSet.add(u.id_prefix);
  const oUniverses = Array.from(uSet).sort();
  const metrics = [...BASE_METRICS, ...Array.from(extraMetrics).sort()];
  const oMap = new Map(rawOutcomes.map((r) => [`${String(r.universe_id ?? "")}\0${String(r.field ?? "")}`, r]));
  const card = "min-w-0 rounded-2xl border border-border/80 bg-card/95 p-3.5";

  const tabs: InPageTabItem[] = [
    {
      id: "coverage-oracle",
      label: "Coverage & Oracle",
      content: (
        <div className="space-y-5">
          <DataSection
            title="Question coverage matrix"
            headers={["Universe", "Report run", "Served head", "Aligned", "Cutoff", "Created"]}
            rows={questionCoverage.map((q) => [
              safeCell(q.universe_id),
              q.report_run_id ? formatShortSha(String(q.report_run_id)) : "missing",
              formatShortSha((q.served_head_run_id as string | null | undefined) ?? null),
              !q.report_run_id ? "missing" : q.matches_served_head === true ? "yes" : q.matches_served_head === false ? "no" : formatCell(null),
              formatCompactUtc(q.cutoff as string | null | undefined),
              formatCompactUtc(q.created_at as string | null | undefined),
            ])}
          />
          <QuestionCoverageDetails questionCoverage={questionCoverage} />
          <div className="space-y-2">
            <h2 className="text-lg font-semibold">Oracle outcomes (mart.oracle_outcomes)</h2>
            <div className="overflow-x-auto rounded-2xl border border-border/80 bg-card/90 p-4" tabIndex={0} role="region" aria-label="Oracle outcomes">
              <table className="w-full text-left text-sm" data-testid="oracle-outcomes-table">
                <thead className="text-gray-400">
                  <tr>
                    <th className="py-1 pr-4">metric</th>
                    {oUniverses.map((u) => (
                      <th key={u} className="py-1 pr-4 font-mono">{u}</th>
                    ))}
                  </tr>
                </thead>
                <tbody className="divide-y divide-border font-mono text-xs">
                  {metrics.map((m) => (
                    <tr key={m}>
                      <td className="py-2 pr-4">{m}</td>
                      {oUniverses.map((u) => (
                        <td key={u} className="py-2 pr-4">{formatOracleCell(oMap.get(`${u}\0${m}`))}</td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      ),
    },
    {
      id: "quality-quotas",
      label: "Quality & Quotas",
      content: stats ? (
        <DatahubFactPanels stats={stats as unknown as Record<string, unknown>} />
      ) : (
        <p className="rounded-2xl border border-border/80 bg-card/90 p-5 text-sm text-muted-foreground">No fact panels loaded.</p>
      ),
    },
    {
      id: "traffic-runs",
      label: "Traffic & Runs",
      count: captureRuns.length || undefined,
      content: (
        <div className="space-y-5">
          <details open={hasFailedCapture} className="min-w-0 rounded-2xl border border-border/80 bg-card/60 p-4">
            <summary className="cursor-pointer select-none text-sm font-semibold text-white">
              Traffic, Sources &amp; Capture runs (sources: {(stats?.sources ?? []).length}, runs: {captureRuns.length}
              {hasFailedCapture ? " · has failures" : ""})
            </summary>
            <div className="mt-4 min-w-0 space-y-6">
              <DataSection
                title="Traffic (external calls, today UTC)"
                headers={["Source", "Calls", "Failed", "Avg ms", "Last call"]}
                rows={(stats?.traffic ?? []).map((t) => [
                  safeCell(t.source),
                  String(t.calls ?? 0),
                  String(t.failed ?? 0),
                  formatCell(t.avg_ms as string | number | null | undefined),
                  formatCompactUtc(t.last_call as string | null | undefined),
                ])}
              />
              <div className="space-y-2">
                <h2 className="text-lg font-semibold">Fetch key and run coverage</h2>
                <LedgerCoverageTable rows={coverage} />
              </div>
              <DataSection
                title="Sources"
                headers={["Source", "Total", "24h", "Last fetch"]}
                rows={(stats?.sources ?? []).map((s) => [
                  safeCell(s.source),
                  String(s.fetches_total ?? 0),
                  String(s.fetches_24h ?? 0),
                  formatCompactUtc(s.last_fetch as string | null | undefined),
                ])}
              />
              <DataSection
                title="Recent capture runs"
                headers={["Universe", "Cutoff", "Resolved", "Failed", "Complete", "Run ID"]}
                rows={captureRuns.map((r) => [
                  safeCell(r.universe_id),
                  formatCompactUtc(r.cutoff as string | null | undefined),
                  `${String(r.resolved ?? 0)}/${String(r.obligations ?? 0)}`,
                  String(r.failed ?? 0),
                  r.complete ? "yes" : "no",
                  formatShortSha(r.run_id as string | null | undefined),
                ])}
              />
            </div>
          </details>
        </div>
      ),
    },
  ];

  return (
    <section aria-labelledby="datahub-heading" className="space-y-4 sm:space-y-5">
      <div className="flex items-center justify-between gap-2">
        <h1 id="datahub-heading" className="text-xl font-bold tracking-tight text-white sm:text-2xl">DataHub</h1>
        <Link href="/admin" className="inline-flex min-h-[34px] shrink-0 items-center rounded-full border border-border bg-card-elevated px-3 py-1 text-xs font-medium text-gray-200 transition hover:border-accent hover:text-white active:opacity-80 sm:min-h-0">
          Operations →
        </Link>
      </div>
      {error && <ReadStateNotice state={{ kind: "error", message: error }} />}
      {Array.isArray(stats?.degraded) && stats.degraded.length > 0 && (
        <div
          role="alert"
          data-testid="datahub-degraded-banner"
          data-read-state="error"
          className="rounded-xl border border-amber-500/40 bg-amber-950/30 p-3.5 text-sm text-amber-200"
        >
          <p className="font-semibold">Degraded DataHub sections ({stats.degraded.length})</p>
          <p className="mt-1 text-xs text-amber-300/90">
            Timed out or unavailable sections are empty below rather than complete: {stats.degraded.join(", ")}
            {stats.cached_at ? ` · Snapshot ${stats.cached_at}` : ""}
          </p>
        </div>
      )}

      {stats && (
        <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3 lg:grid-cols-6 sm:gap-3" data-testid="datahub-summary-strip">
          <div className={card}>
            <div className="flex items-center justify-between gap-1 text-[11px] text-muted-foreground">
              <span>Question Coverage</span>
              <span className={badgeTone(qUnaligned > 0 ? "red" : qNegDelta > 0 ? "amber" : "emerald")}>
                {qUnaligned > 0 ? `${qUnaligned} unaligned` : qNegDelta > 0 ? `${qNegDelta} drops` : "aligned"}
              </span>
            </div>
            <div className="mt-1.5 font-mono text-lg font-bold text-white">
              {qDenom > 0 ? `${qAnswered}/${qDenom}` : "0/0"}
            </div>
          </div>
          <div className={card}>
            <div className="flex items-center justify-between gap-1 text-[11px] text-muted-foreground">
              <span>Oracle Truth</span>
              <span className={badgeTone(oracleDisagreements.length > 0 ? "red" : "emerald")}>
                {oracleDisagreements.length} disagree
              </span>
            </div>
            <div className="mt-1.5 font-mono text-lg font-bold text-white">
              {agreePct}% ({totalCompared})
            </div>
          </div>
          <div className={card}>
            <div className="flex flex-wrap items-center justify-between gap-1 min-w-0 text-[11px] text-muted-foreground">
              <span>Output Invariants</span>
              <span
                className={badgeTone(
                  criticalViolations > 0 ? "red" : factViolations > 0 ? "amber" : "emerald",
                )}
              >
                {criticalViolations > 0
                  ? `${criticalViolations} critical`
                  : factViolations > 0
                    ? `${factViolations} fact notes`
                    : "0 violations"}
              </span>
            </div>
            <div className="mt-1.5 font-mono text-lg font-bold text-white">
              {criticalHeld}/{criticalTotal} critical held
            </div>
          </div>
          <div className={card}>
            <div className="flex items-center justify-between gap-1 text-[11px] text-muted-foreground">
              <span>Vendor Quotas</span>
              <span className={badgeTone(maxQuotaPct >= 100 ? "red" : maxQuotaPct >= 70 ? "amber" : "emerald")}>
                {maxQuotaPct >= 100 ? "over" : maxQuotaPct >= 70 ? "high" : "ok"}
              </span>
            </div>
            <div className="mt-1.5 font-mono text-lg font-bold text-white">
              {formatCell(formatRatio(maxQuotaPct))}% max
            </div>
          </div>
          <div className={card}>
            <div className="flex items-center justify-between gap-1 text-[11px] text-muted-foreground">
              <span>LLM Usage</span>
              <span className={badgeTone(llmErrors > 0 ? "amber" : "emerald")}>
                {llmErrors} err/ref
              </span>
            </div>
            <div className="mt-1.5 font-mono text-lg font-bold text-white">{llmCalls} calls</div>
          </div>
          <div className={card}>
            <div className="flex flex-wrap items-center justify-between gap-1 min-w-0 text-[11px] text-muted-foreground">
              <span>DB Hygiene</span>
              <span className={badgeTone(zeroScanCount === 0 && idleTablesCount === 0 ? "emerald" : "amber")}>
                {zeroScanCount === 0 && idleTablesCount === 0 ? "clean" : "review"}
              </span>
            </div>
            <div className="mt-1.5 font-mono text-lg font-bold text-white">
              {zeroScanCount} 0-scan idx
            </div>
            <div className="mt-0.5 font-mono text-[10px] text-muted-foreground">
              {idleTablesCount} idle tables
            </div>
          </div>
        </div>
      )}

      <InPageTabs tabs={tabs} defaultTab="coverage-oracle" ariaLabel="DataHub sections" />
    </section>
  );
}
