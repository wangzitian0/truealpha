import Link from "next/link";
import { api } from "@/client/api";
import { DASHBOARD_STRATEGY_ID } from "@/client/strategy";
import { IconSearch } from "@/components/icons";
import { ReadStateNotice } from "@/components/read-state";
import { TraceInputsTable } from "@/components/trace-inputs-table";
import { loadAuthed } from "../../_load";

export const dynamic = "force-dynamic";

export default async function TracePage({ searchParams }: { searchParams: Promise<{ issuer_id?: string; issuer?: string; cutoff?: string }> }) {
  const params = await searchParams;
  const issuer = params.issuer_id ?? params.issuer ?? "";
  const { data: bundle, error } = await loadAuthed("/research/trace", async (opts) => {
    const [trace, coverage] = await Promise.all([
      issuer ? api.getTrace({ issuer_id: issuer, cutoff: params.cutoff || undefined }, opts) : Promise.resolve(null),
      api.getPanelCoverage({ strategy_id: DASHBOARD_STRATEGY_ID }, opts).catch(() => null),
    ]);
    return { trace, decisions: coverage?.decisions ?? [] };
  });
  const data = bundle?.trace ?? null;
  const quickIssuers = (bundle?.decisions ?? []).slice(0, 12);

  return (
    <section aria-labelledby="trace-heading" className="space-y-6">
      <div>
        <h1 id="trace-heading" className="text-2xl font-bold tracking-tight text-white sm:text-3xl">Output trace</h1>
        <p className="mt-1.5 text-sm text-muted-foreground">Resolves a materialized output to its <code className="text-accent-hover">mart.metric_node_values</code> lineage.</p>
      </div>
      <form method="get" action="/research/trace" className="flex flex-col gap-3 rounded-2xl border border-border/80 bg-card/90 p-4 text-xs" data-testid="trace-issuer-picker">
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
          <label htmlFor="trace-issuer-input" className="text-xs font-medium text-muted-foreground sm:shrink-0">Issuer ID</label>
          <div className="relative flex min-w-0 flex-1 items-center">
            <IconSearch className="pointer-events-none absolute left-3 h-4 w-4 text-muted-foreground" />
            <input
              id="trace-issuer-input"
              name="issuer_id"
              defaultValue={issuer}
              placeholder="issuer:cik:0000320193"
              className="min-h-[44px] w-full rounded-xl border border-border bg-background/80 pl-9 pr-3 py-2 font-mono text-base text-white placeholder:text-muted-foreground focus:border-accent sm:min-h-0 sm:text-xs"
            />
          </div>
          <button type="submit" className="min-h-[44px] rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white transition hover:bg-accent-hover active:opacity-85 sm:min-h-0 sm:text-xs">
            Inspect trace
          </button>
        </div>
        {quickIssuers.length > 0 && (
          <div className="flex items-center gap-1.5 overflow-x-auto no-scrollbar pb-0.5 sm:flex-wrap">
            <span className="shrink-0 text-muted-foreground">Quick pick:</span>
            {quickIssuers.map((d) => (
              <Link
                key={d.issuer_id}
                href={`/research/trace?issuer_id=${encodeURIComponent(d.issuer_id)}&cutoff=${encodeURIComponent(d.cutoff_at)}`}
                className={`shrink-0 whitespace-nowrap rounded-full border px-3 py-1.5 font-mono transition active:opacity-80 sm:px-2.5 sm:py-1 ${
                  d.issuer_id === issuer
                    ? "border-accent bg-accent/20 text-white"
                    : "border-border bg-background/50 text-gray-300 hover:border-accent hover:text-white"
                }`}
              >
                {d.label}
              </Link>
            ))}
          </div>
        )}
      </form>
      {error && <ReadStateNotice state={{ kind: "error", message: error }} />}
      {!issuer && quickIssuers.length === 0 && <ReadStateNotice state={{ kind: "empty" }} />}
      {data && !data.available && <ReadStateNotice state={{ kind: "unavailable", reason: data.reason ?? "trace_not_found" }} />}
      {data?.available && (
        <dl className="space-y-4 rounded-2xl border border-border/80 bg-card/90 p-4 text-sm sm:p-5">
          <div>
            <dt className="text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">Trace ID</dt>
            <dd data-evidence="true" className="mt-1 font-mono text-xs text-gray-200">{data.trace_id || "—"}</dd>
          </div>
          <div>
            <dt className="text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">Subject / cutoff</dt>
            <dd className="mt-1 flex flex-wrap items-center gap-1.5" title={data.issuer_id}>
              <span className="font-medium text-white">{data.label}</span>
              <code data-evidence="true" className="rounded-md bg-gray-500/15 px-1.5 py-0.5 font-mono text-xs text-muted-foreground">{data.issuer_id}</code>
              {data.cutoff_at ? <span className="font-mono text-xs text-muted-foreground">@ {data.cutoff_at}</span> : null}
            </dd>
          </div>
          <div>
            <dt className="text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">Decision inputs</dt>
            <dd>
              <TraceInputsTable
                nodeValues={data.node_values ?? []}
                lineageResultId={data.lineage_result_id ?? null}
                lineageInputs={data.lineage_inputs as never}
                mode="lineage"
              />
            </dd>
          </div>
        </dl>
      )}
    </section>
  );
}
