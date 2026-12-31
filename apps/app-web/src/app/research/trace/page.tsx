import Link from "next/link";
import { api } from "@/client/api";
import { DASHBOARD_STRATEGY_ID } from "@/client/strategy";
import { IconSearch } from "@/components/icons";
import { splitIssuerLabel } from "@/components/label-utils";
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
    <section aria-labelledby="trace-heading" className="space-y-3 sm:space-y-5">
      <h1 id="trace-heading" className="text-xl font-bold tracking-tight text-white sm:text-2xl">Lineage Trace</h1>

      <form method="get" action="/research/trace" className="space-y-2.5 rounded-2xl border border-border/80 bg-card/95 p-3.5 text-xs" data-testid="trace-issuer-picker">
        {quickIssuers.length > 0 && (
          <div className="flex items-center gap-1.5 overflow-x-auto no-scrollbar pb-0.5 sm:flex-wrap">
            {quickIssuers.map((d) => {
              const { ticker } = splitIssuerLabel(d.label);
              return (
                <Link
                  key={d.issuer_id}
                  href={`/research/trace?issuer_id=${encodeURIComponent(d.issuer_id)}&cutoff=${encodeURIComponent(d.cutoff_at)}`}
                  className={`shrink-0 whitespace-nowrap rounded-full border px-3 py-1 font-mono text-xs transition active:opacity-80 ${
                    d.issuer_id === issuer
                      ? "border-accent bg-accent/20 font-semibold text-white"
                      : "border-border bg-background/60 text-gray-300 hover:border-accent hover:text-white"
                  }`}
                >
                  {ticker}
                </Link>
              );
            })}
          </div>
        )}
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
          <div className="relative flex min-w-0 flex-1 items-center">
            <IconSearch className="pointer-events-none absolute left-3 h-4 w-4 text-muted-foreground" />
            <input
              id="trace-issuer-input"
              name="issuer_id"
              defaultValue={issuer}
              aria-label="Issuer ID"
              placeholder="Paste issuer ID…"
              className="min-h-[42px] w-full rounded-xl border border-border bg-background/80 pl-9 pr-3 py-1.5 font-mono text-base text-white placeholder:text-muted-foreground focus:border-accent sm:min-h-0 sm:text-xs"
            />
          </div>
          <button type="submit" className="min-h-[42px] shrink-0 rounded-xl bg-accent px-4 py-2 text-xs font-semibold text-white transition hover:bg-accent-hover active:opacity-85 sm:min-h-0">
            Inspect
          </button>
        </div>
      </form>

      {error && <ReadStateNotice state={{ kind: "error", message: error }} />}
      {!issuer && quickIssuers.length === 0 && <ReadStateNotice state={{ kind: "empty" }} />}
      {data && !data.available && <ReadStateNotice state={{ kind: "unavailable", reason: data.reason ?? "trace_not_found" }} />}

      {data?.available && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-border/80 bg-card/95 px-4 py-3 text-xs">
            <div className="min-w-0">
              <div className="font-semibold text-white">{data.label}</div>
              <div className="mt-0.5 font-mono text-[11px] text-muted-foreground">
                {data.cutoff_at ? `Cutoff ${data.cutoff_at.slice(0, 10)}` : ""}
                <code data-evidence="true" className="sr-only">{data.issuer_id}</code>
                <span data-evidence="true" className="sr-only">{data.trace_id}</span>
              </div>
            </div>
            <Link
              href={`/research/entities/${encodeURIComponent(data.issuer_id)}`}
              className="shrink-0 rounded-full border border-border bg-card-elevated px-3 py-1 font-medium text-accent-hover hover:border-accent"
            >
              Entity →
            </Link>
          </div>
          <TraceInputsTable
            nodeValues={data.node_values ?? []}
            lineageResultId={data.lineage_result_id ?? null}
            lineageInputs={data.lineage_inputs as never}
            mode="lineage"
          />
        </div>
      )}
    </section>
  );
}
