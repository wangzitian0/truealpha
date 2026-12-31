import { api } from "@/client/api";
import { formatCell, formatCompactUtc, formatRatio, formatShortSha } from "@/client/format";
import { RUNS_EMPTY_MESSAGE, RUNS_UNAVAILABLE_MESSAGE } from "@/client/read-state";
import { HeadRollbackControl } from "@/components/head-rollback-control";
import { ReadStateNotice } from "@/components/read-state";
import { ResearchTable } from "@/components/research-table";
import { TriggerRunButton } from "@/components/trigger-run-button";
import { TriggerRunSheet } from "@/components/trigger-run-sheet";
import { loadAuthed } from "../_load";

export const dynamic = "force-dynamic";

function scalar(v: unknown): string {
  if (v === null || v === undefined || v === "") return formatCell(null);
  if (typeof v === "string" || typeof v === "number" || typeof v === "boolean") return formatCell(v);
  return formatCell(JSON.stringify(v));
}

function depTone(status: string): string {
  if (status === "present") return "border-emerald-500/40 bg-emerald-500/10 text-emerald-300";
  if (status === "absent") return "border-red-500/40 bg-red-500/10 text-red-300";
  return "border-amber-500/40 bg-amber-500/10 text-amber-300";
}

function pillTone(tone: "emerald" | "red" | "amber" | "neutral"): string {
  if (tone === "emerald") return "inline-block whitespace-nowrap rounded-full border border-emerald-500/40 bg-emerald-500/10 px-2 py-0.5 text-[10px] font-medium text-emerald-300";
  if (tone === "red") return "inline-block whitespace-nowrap rounded-full border border-red-500/40 bg-red-500/10 px-2 py-0.5 text-[10px] font-medium text-red-300";
  if (tone === "amber") return "inline-block whitespace-nowrap rounded-full border border-amber-500/40 bg-amber-500/10 px-2 py-0.5 text-[10px] font-medium text-amber-300";
  return "inline-block whitespace-nowrap rounded-full border border-border bg-card px-2 py-0.5 text-[10px] font-medium text-gray-300";
}

function verdictLabel(row: Record<string, unknown>): string {
  const state = row.freshness_state;
  if (state === "future" || row.future === true) return "FUTURE";
  if (state === "stale") return "STALE";
  if (state === "missing") return "MISSING";
  if (row.ok === true) return "pass";
  if (row.ok === false) return "fail";
  return "pending";
}

function verdictTone(label: string): "emerald" | "red" | "amber" {
  if (label === "pass") return "emerald";
  if (label === "pending" || label === "FUTURE") return "amber";
  return "red";
}

function verdictPriority(row: Record<string, unknown>): number {
  const label = verdictLabel(row);
  if (label === "STALE" || label === "MISSING" || label === "fail" || label === "FUTURE") return 0;
  if (label === "pending") return 1;
  return 2;
}

function ageLimitLabel(row: Record<string, unknown>): string {
  const age = row.age_hours;
  const maxAge = row.max_age_hours;
  if (typeof age === "number" && typeof maxAge === "number") return `${age.toFixed(1)} / ${maxAge.toFixed(0)}h`;
  if (typeof maxAge === "number") return `— / ${maxAge.toFixed(0)}h`;
  return "—";
}

export default async function AdminOpsPage() {
  const { data: ops, error } = await loadAuthed("/admin", (opts) => api.getAdminOps(opts), { admin: true });
  const card = "min-w-0 rounded-2xl border border-border/80 bg-card/95 p-3.5";
  const td = "px-4 py-2";
  const dependencies = (ops?.dependencies ?? []) as Record<string, unknown>[];
  const servedHeads = (ops?.served_heads ?? []) as Record<string, unknown>[];
  const recentCaptureRuns = (ops?.recent_capture_runs ?? []) as Record<string, unknown>[];
  const dagsterDaemon = (ops?.dagster_daemon ?? {}) as Record<string, unknown>;
  const nightlyVerdicts = (ops?.nightly_verdicts ?? []) as Record<string, unknown>[];
  const failedJobErrors = (ops?.failed_job_errors ?? []) as Record<string, unknown>[];
  const triggerQueue = (ops?.trigger_queue ?? []) as Record<string, unknown>[];
  const rollbackRequests = (ops?.rollback_requests ?? []) as Record<string, unknown>[];

  const sortedVerdicts = [...nightlyVerdicts].sort(
    (a, b) => verdictPriority(a) - verdictPriority(b) || String(a.check_name ?? "").localeCompare(String(b.check_name ?? "")),
  );
  const presentDeps = dependencies.filter((d) => d.status === "present").length;
  const freshHeads = servedHeads.filter((h) => h.freshness === "fresh" && h.availability === "available" && h.run_id).length;
  const passVerdicts = nightlyVerdicts.filter((v) => verdictLabel(v) === "pass").length;
  const badVerdicts = nightlyVerdicts.filter((v) => {
    const l = verdictLabel(v);
    return l === "fail" || l === "STALE" || l === "MISSING" || l === "FUTURE" || l === "pending";
  }).length;
  const missingEngineSha = !ops?.data_engine?.git_sha;
  const shaMismatch = Boolean(ops?.app_git_sha && ops?.data_engine?.git_sha && ops.app_git_sha !== ops.data_engine.git_sha);
  const daemonStatus = String(dagsterDaemon.status ?? "unavailable");
  const daemonTone: "emerald" | "amber" | "red" =
    daemonStatus === "healthy" ? "emerald" : daemonStatus === "unavailable" ? "amber" : "red";
  const pendingTriggers = triggerQueue.filter((t) => !t.consumed_at).length;
  const pendingRollbacks = rollbackRequests.filter((rb) => !rb.consumed_at).length;

  const groupedFailedErrors = Array.from(
    failedJobErrors
      .reduce((acc, row) => {
        const msg = String(row.first_line_error ?? "").trim() || "Unknown error";
        const jobName = String(row.job_name ?? "unknown");
        const recovered = Boolean(row.recovered);
        const key = `${jobName}\0${msg}`;
        const existing = acc.get(key);
        if (existing) {
          existing.count += 1;
          existing.recovered = existing.recovered || recovered;
        } else {
          acc.set(key, {
            msg,
            jobName,
            recovered,
            latestRunId: String(row.run_id ?? ""),
            latestLoggedAt: String(row.logged_at ?? ""),
            count: 1,
          });
        }
        return acc;
      }, new Map<string, { msg: string; jobName: string; recovered: boolean; latestRunId: string; latestLoggedAt: string; count: number }>())
      .values(),
  );

  const hasAlerts = badVerdicts > 0 || groupedFailedErrors.length > 0 || shaMismatch || daemonTone !== "emerald";

  return (
    <section aria-labelledby="admin-heading" className="space-y-4 sm:space-y-5">
      <div className="flex items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <h1 id="admin-heading" className="text-xl font-bold tracking-tight text-white sm:text-2xl">Operations</h1>
          {ops && (
            <span className={pillTone(hasAlerts ? "amber" : "emerald")}>
              {hasAlerts ? "attention" : "healthy"}
            </span>
          )}
        </div>
        <TriggerRunSheet>
          <TriggerRunButton />
        </TriggerRunSheet>
      </div>

      {error && <ReadStateNotice state={{ kind: "error", message: error }} />}

      {ops && (
        <>
          {/* Screen-1 Health Grid */}
          <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3 lg:grid-cols-6 sm:gap-3" data-testid="admin-ops-summary">
            <div className={card}>
              <div className="flex items-center justify-between gap-1 text-[11px] text-muted-foreground">
                <span>Release</span>
                <span className={pillTone(shaMismatch ? "red" : missingEngineSha ? "amber" : "emerald")}>
                  {shaMismatch ? "drift" : missingEngineSha ? "no sha" : "ok"}
                </span>
              </div>
              <div className="mt-1.5 font-mono text-xs text-gray-200">app {formatShortSha(ops.app_git_sha)}</div>
              <div className="mt-0.5 font-mono text-[11px] text-muted-foreground">eng {formatShortSha(ops.data_engine?.git_sha)}</div>
            </div>
            <div className={card}>
              <div className="flex items-center justify-between gap-1 text-[11px] text-muted-foreground">
                <span>Dagster Daemon</span>
                <span className={pillTone(daemonTone)}>{daemonStatus}</span>
              </div>
              <div className="mt-1.5 font-mono text-xs font-semibold text-white">
                {typeof dagsterDaemon.age_seconds === "number" ? `${dagsterDaemon.age_seconds}s ago` : "unprobed"}
              </div>
              <div className="mt-0.5 truncate font-mono text-[10px] text-muted-foreground">
                {dagsterDaemon.latest_heartbeat_at ? formatCompactUtc(String(dagsterDaemon.latest_heartbeat_at)) : "no heartbeat"}
              </div>
            </div>
            <div className={card}>
              <div className="flex items-center justify-between gap-1 text-[11px] text-muted-foreground">
                <span>Dependencies</span>
                <span className={pillTone(presentDeps === dependencies.length && dependencies.length > 0 ? "emerald" : "amber")}>
                  {presentDeps}/{dependencies.length}
                </span>
              </div>
              <div className="mt-1.5 font-mono text-lg font-bold text-white">
                {presentDeps}/{dependencies.length}
              </div>
            </div>
            <div className={card}>
              <div className="flex items-center justify-between gap-1 text-[11px] text-muted-foreground">
                <span>Served Heads</span>
                <span className={pillTone(freshHeads === servedHeads.length && servedHeads.length > 0 ? "emerald" : "red")}>
                  {freshHeads === servedHeads.length && servedHeads.length > 0 ? "fresh" : "check"}
                </span>
              </div>
              <div className="mt-1.5 font-mono text-lg font-bold text-white">
                {freshHeads}/{servedHeads.length}
              </div>
            </div>
            <div className={card}>
              <div className="flex items-center justify-between gap-1 text-[11px] text-muted-foreground">
                <span>Nightly Verdicts</span>
                <span className={pillTone(nightlyVerdicts.length === 0 || badVerdicts > 0 ? "red" : "emerald")}>
                  {nightlyVerdicts.length === 0 ? "empty" : badVerdicts > 0 ? `${badVerdicts} red` : "pass"}
                </span>
              </div>
              <div className="mt-1.5 font-mono text-lg font-bold text-white">
                {passVerdicts}/{nightlyVerdicts.length}
              </div>
            </div>
            <div className={card}>
              <div className="flex items-center justify-between gap-1 text-[11px] text-muted-foreground">
                <span>Failed Jobs</span>
                <span className={pillTone(failedJobErrors.length > 0 ? "red" : "emerald")}>
                  {failedJobErrors.length > 0 ? "errors" : "clean"}
                </span>
              </div>
              <div className="mt-1.5 font-mono text-lg font-bold text-white">{failedJobErrors.length}</div>
            </div>
          </div>

          {/* Alerts First: Failed job errors expand immediately when non-empty */}
          {groupedFailedErrors.length > 0 && (
            <div className="space-y-2">
              <h2 className="text-sm font-semibold text-white">
                Failed job errors ({failedJobErrors.length} recent · {groupedFailedErrors.length} unique)
              </h2>
              <ResearchTable caption="Failed job errors" headers={["Count", "Job", "Status", "Latest run", "Latest logged", "First-line error"]}>
                {groupedFailedErrors.map((g) => (
                  <tr key={`${g.jobName}-${g.latestRunId}-${g.msg.slice(0, 32)}`} className="border-t border-border font-mono text-xs">
                    <td className={td}><span className={pillTone(g.count > 1 ? "red" : "amber")}>×{g.count}</span></td>
                    <td className={td}>{g.jobName}</td>
                    <td className={td}>
                      <span className={pillTone(g.recovered ? "emerald" : "red")}>
                        {g.recovered ? "recovered" : "failing"}
                      </span>
                    </td>
                    <td className={td} title={g.latestRunId}>{formatShortSha(g.latestRunId)}</td>
                    <td className={`${td} whitespace-nowrap`}>{formatCompactUtc(g.latestLoggedAt)}</td>
                    <td className={`${td} text-red-300`}>{g.msg}</td>
                  </tr>
                ))}
              </ResearchTable>
            </div>
          )}

          {/* Nightly Verdicts: auto-open when red/stale/missing exist, collapse when all green */}
          <details open={badVerdicts > 0 || sortedVerdicts.length === 0} className="rounded-2xl border border-border/80 bg-card/60 p-3.5 sm:p-4">
            <summary className="flex cursor-pointer list-none items-center justify-between gap-2 select-none">
              <h2 className="text-sm font-semibold text-white">Nightly verdicts ({passVerdicts}/{nightlyVerdicts.length} pass)</h2>
              <span className={pillTone(badVerdicts > 0 || nightlyVerdicts.length === 0 ? "red" : "emerald")}>
                {badVerdicts > 0 ? `${badVerdicts} issues` : nightlyVerdicts.length === 0 ? "empty" : "all pass"}
              </span>
            </summary>
            <div className="mt-3">
              {sortedVerdicts.length === 0 ? (
                <p className="text-xs text-muted-foreground">No nightly verdicts recorded yet.</p>
              ) : (
                <ResearchTable
                  caption="Nightly verdicts"
                  headers={["Check", "Verdict", "Age / Max", "Ran at", "Summary", "Dagster run"]}
                  filterPlaceholder="Filter check or verdict…"
                >
                  {sortedVerdicts.map((v) => {
                    const label = verdictLabel(v);
                    return (
                      <tr key={String(v.check_name ?? "")} className="border-t border-border font-mono text-xs">
                        <td className={td}>{scalar(v.check_name)}</td>
                        <td className={td}><span className={pillTone(verdictTone(label))}>{label}</span></td>
                        <td className={td}>{ageLimitLabel(v)}</td>
                        <td className={`${td} whitespace-nowrap`}>{formatCompactUtc(v.ran_at as string | null | undefined)}</td>
                        <td className={`${td} font-sans`}>{scalar(v.summary)}</td>
                        <td className={`${td} text-gray-400`} title={String(v.dagster_run_id ?? "")}>{formatShortSha(v.dagster_run_id as string | null | undefined)}</td>
                      </tr>
                    );
                  })}
                </ResearchTable>
              )}
            </div>
          </details>

          {/* Dependencies: auto-open if any non-present */}
          {dependencies.length > 0 && (
            <details open={presentDeps < dependencies.length} className="rounded-2xl border border-border/80 bg-card/60 p-3.5 sm:p-4">
              <summary className="flex cursor-pointer list-none items-center justify-between gap-2 select-none">
                <h2 className="text-sm font-semibold text-white">Dependencies ({presentDeps}/{dependencies.length} present)</h2>
                <span className={pillTone(presentDeps === dependencies.length ? "emerald" : "amber")}>
                  {presentDeps === dependencies.length ? "ok" : "degraded"}
                </span>
              </summary>
              <div className="mt-3 grid gap-2.5 md:grid-cols-3">
                {dependencies.map((d) => {
                  const status = String(d.status ?? "unknown");
                  return (
                    <div key={String(d.name ?? "")} className="rounded-xl border border-border/70 bg-background/50 p-3">
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-mono text-xs font-semibold text-white">{scalar(d.name)}</span>
                        <span className={`rounded-full border px-2 py-0.5 text-[10px] ${depTone(status)}`}>{status}</span>
                      </div>
                      <div className="mt-1 font-mono text-[11px] text-muted-foreground">
                        {d.elapsed_ms !== undefined && d.elapsed_ms !== null ? `${String(d.elapsed_ms)} ms` : formatCell(null)} · {scalar(d.detail)}
                      </div>
                    </div>
                  );
                })}
              </div>
            </details>
          )}

          {/* Served Heads + Rollback Control */}
          <details open={freshHeads < servedHeads.length} className="rounded-2xl border border-border/80 bg-card/60 p-3.5 sm:p-4">
            <summary className="flex cursor-pointer list-none items-center justify-between gap-2 select-none">
              <h2 className="text-sm font-semibold text-white">Served heads ({freshHeads}/{servedHeads.length} fresh)</h2>
              <span className={pillTone(freshHeads === servedHeads.length && servedHeads.length > 0 ? "emerald" : "amber")}>
                {servedHeads.length === 0 ? "none" : freshHeads === servedHeads.length ? "fresh" : "stale"}
              </span>
            </summary>
            <div className="mt-3 space-y-3">
              {servedHeads.length === 0 ? (
                <p className="text-xs text-muted-foreground">No served heads recorded in mart.served_head yet.</p>
              ) : (
                <ResearchTable
                  caption="Served heads"
                  headers={["Universe", "Version", "Factor", "Seq", "Freshness", "Availability", "Age / Limit (h)", "Served run", "Head run", "Withhold / Staleness"]}
                >
                  {servedHeads.map((h, i) => {
                    const freshOk = h.freshness === "fresh";
                    const availOk = h.availability === "available" && Boolean(h.run_id);
                    return (
                      <tr key={`${String(h.universe_id ?? "")}-${String(h.factor_id ?? "")}-${i}`} className="border-t border-border font-mono text-xs">
                        <td className={td}>{scalar(h.universe_id)}</td>
                        <td className={td}>{scalar(h.universe_version)}</td>
                        <td className={td}>{scalar(h.factor_id)}</td>
                        <td className={td}>{scalar(h.sequence)}</td>
                        <td className={td}><span className={pillTone(freshOk ? "emerald" : "amber")}>{scalar(h.freshness)}</span></td>
                        <td className={td}><span className={pillTone(availOk ? "emerald" : "red")}>{scalar(h.availability)}</span></td>
                        <td className={td}>
                          {formatCell(formatRatio(h.age_hours as number | string | null | undefined))} /{" "}
                          {formatCell(formatRatio(h.limit_hours as number | string | null | undefined))}
                        </td>
                        <td className={td} title={String(h.run_id ?? "")}>{formatCell(h.run_id ? formatShortSha(String(h.run_id)) : "withheld")}</td>
                        <td className={td} title={String(h.head_run_id ?? "")}>{formatShortSha(h.head_run_id as string | null | undefined)}</td>
                        <td className={td}>{scalar(h.staleness_reason)}</td>
                      </tr>
                    );
                  })}
                </ResearchTable>
              )}
              <HeadRollbackControl heads={servedHeads} captureRuns={recentCaptureRuns} />
            </div>
          </details>

          {/* Recent Runs (always visible directly below health & alerts) */}
          <div className="space-y-2">
            <h2 className="text-sm font-semibold text-white">Recent runs</h2>
            {typeof ops.runs === "string" ? <p className="text-xs text-muted-foreground">{RUNS_UNAVAILABLE_MESSAGE}</p>
              : (ops.runs ?? []).length === 0 ? <p className="text-xs text-muted-foreground">{RUNS_EMPTY_MESSAGE}</p> : (
              <>
                <div className="divide-y divide-border/60 overflow-hidden rounded-2xl border border-border/80 bg-card/95 md:hidden">
                  {ops.runs.slice(0, 12).map((r) => (
                    <div key={r.run_id} className="flex items-center justify-between gap-2 px-3.5 py-2.5 text-xs">
                      <div className="min-w-0">
                        <div className="truncate font-mono font-semibold text-white">{r.job_name}</div>
                        <div className="mt-0.5 font-mono text-[10px] text-muted-foreground">
                          {formatCompactUtc(r.created_at)} · {formatCell(r.duration_seconds)}s
                        </div>
                      </div>
                      <span className={pillTone(r.status === "SUCCESS" ? "emerald" : r.status === "FAILURE" ? "red" : "amber")}>
                        {r.status}
                      </span>
                    </div>
                  ))}
                </div>
                <div className="hidden md:block">
                  <ResearchTable caption="Recent runs" headers={["Job", "Status", "Created", "Duration (s)", "Run ID"]} filterPlaceholder="Filter job or status…">
                    {ops.runs.map((r) => (
                      <tr key={r.run_id} className="border-t border-border font-mono text-xs">
                        <td className={td}>{r.job_name}</td>
                        <td className={td}><span className={pillTone(r.status === "SUCCESS" ? "emerald" : r.status === "FAILURE" ? "red" : "amber")}>{r.status}</span></td>
                        <td className={`${td} whitespace-nowrap`}>{formatCompactUtc(r.created_at)}</td>
                        <td className={td}>{formatCell(r.duration_seconds)}</td>
                        <td className={`${td} text-gray-400`} title={r.run_id}>{formatShortSha(r.run_id)}</td>
                      </tr>
                    ))}
                  </ResearchTable>
                </div>
              </>
            )}
          </div>

          {(triggerQueue.length > 0 || rollbackRequests.length > 0) && (
            <details open={pendingTriggers > 0 || pendingRollbacks > 0} className="rounded-2xl border border-border/80 bg-card/60 p-3.5 sm:p-4">
              <summary className="cursor-pointer select-none text-sm font-semibold text-white">
                Queues (triggers: {triggerQueue.length}, rollbacks: {rollbackRequests.length}
                {pendingTriggers + pendingRollbacks > 0 ? ` · ${pendingTriggers + pendingRollbacks} pending` : ""})
              </summary>
              <div className="mt-4 grid gap-6 lg:grid-cols-2">
                <div className="space-y-2">
                  <h2 className="text-sm font-semibold text-white">Trigger queue</h2>
                  {triggerQueue.length === 0 ? (
                    <p className="text-xs text-muted-foreground">No trigger requests queued.</p>
                  ) : (
                    <ResearchTable caption="Trigger queue" headers={["ID", "Job", "Force fetch", "Requested at", "Consumed at", "Run key"]}>
                      {triggerQueue.map((t) => (
                        <tr key={String(t.request_id ?? "")} className="border-t border-border font-mono text-xs">
                          <td className={td}>{scalar(t.request_id)}</td>
                          <td className={td}>{scalar(t.job_name)}</td>
                          <td className={td}>{scalar(t.force_fetch)}</td>
                          <td className={td}>{scalar(t.requested_at)}</td>
                          <td className={td}>{t.consumed_at ? scalar(t.consumed_at) : "pending"}</td>
                          <td className={td}>{scalar(t.launched_run_key)}</td>
                        </tr>
                      ))}
                    </ResearchTable>
                  )}
                </div>
                <div className="space-y-2">
                  <h2 className="text-sm font-semibold text-white">Rollback queue</h2>
                  {rollbackRequests.length === 0 ? (
                    <p className="text-xs text-muted-foreground">No rollback requests queued.</p>
                  ) : (
                    <ResearchTable caption="Rollback queue" headers={["ID", "Universe", "Target run", "Reason", "Consumed at", "Pointer"]}>
                      {rollbackRequests.map((rb) => (
                        <tr key={String(rb.request_id ?? "")} className="border-t border-border font-mono text-xs">
                          <td className={td}>{scalar(rb.request_id)}</td>
                          <td className={td}>{scalar(rb.universe_id)}</td>
                          <td className={td}>{formatShortSha(rb.target_run_id as string | null | undefined)}</td>
                          <td className={`${td} font-sans`}>{scalar(rb.reason)}</td>
                          <td className={td}>{rb.consumed_at ? scalar(rb.consumed_at) : "pending"}</td>
                          <td className={td}>{formatShortSha(rb.result_pointer_id as string | null | undefined)}</td>
                        </tr>
                      ))}
                    </ResearchTable>
                  )}
                </div>
              </div>
            </details>
          )}
        </>
      )}
    </section>
  );
}
