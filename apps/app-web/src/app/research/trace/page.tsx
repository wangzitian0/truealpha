import Link from "next/link";
import { api } from "@/client/api";
import { DASHBOARD_STRATEGY_ID } from "@/client/strategy";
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
        <h1 id="trace-heading" className="text-2xl font-bold tracking-tight">Output trace</h1>
        <p className="mt-2 text-sm text-gray-400">Resolves a materialized output to its <code className="text-accent">mart.metric_node_values</code> lineage.</p>
      </div>
      <form method="get" action="/research/trace" className="flex flex-wrap items-center gap-2 rounded-xl border border-border bg-card p-3 text-xs" data-testid="trace-issuer-picker">
        <label htmlFor="trace-issuer-input" className="text-gray-400">Issuer ID</label>
        <input
          id="trace-issuer-input"
          name="issuer_id"
          defaultValue={issuer}
          placeholder="issuer:cik:0000320193"
          className="min-w-[240px] flex-1 rounded border border-border bg-background px-2.5 py-1 font-mono text-white"
        />
        <button type="submit" className="rounded bg-accent px-3 py-1 font-medium text-white hover:opacity-90">Inspect trace</button>
        {quickIssuers.length > 0 && (
          <div className="flex w-full flex-wrap items-center gap-1.5 pt-1">
            <span className="text-gray-500">Quick pick:</span>
            {quickIssuers.map((d) => (
              <Link
                key={d.issuer_id}
                href={`/research/trace?issuer_id=${encodeURIComponent(d.issuer_id)}&cutoff=${encodeURIComponent(d.cutoff_at)}`}
                className={`rounded-full border px-2 py-0.5 font-mono transition ${
                  d.issuer_id === issuer
                    ? "border-accent bg-accent/15 text-white"
                    : "border-border text-gray-300 hover:border-accent hover:text-white"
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
        <dl className="space-y-4 rounded-xl border border-border bg-card p-5 text-sm">
          <div>
            <dt className="text-gray-500">Trace ID</dt>
            <dd data-evidence="true" className="font-mono text-xs text-gray-200">{data.trace_id || "—"}</dd>
          </div>
          <div>
            <dt className="text-gray-500">Subject / cutoff</dt>
            <dd title={data.issuer_id}>
              <span>{data.label}</span>{" "}
              <code data-evidence="true" className="ml-1 rounded bg-gray-500/15 px-1.5 py-0.5 font-mono text-xs text-gray-400">{data.issuer_id}</code>
              {data.cutoff_at ? ` @ ${data.cutoff_at}` : ""}
            </dd>
          </div>
          <div>
            <dt className="text-gray-500">Decision inputs</dt>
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
