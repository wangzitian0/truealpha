import Link from "next/link";
import { api } from "@/client/api";
import { DASHBOARD_STRATEGY_ID } from "@/client/strategy";
import { IconSearch } from "@/components/icons";
import { splitIssuerLabel } from "@/components/label-utils";
import { ReadStateNotice } from "@/components/read-state";
import { TraceInputsTable } from "@/components/trace-inputs-table";
import { TraceVintageExplorer } from "@/components/trace-vintage-explorer";
import { loadAuthed } from "../../_load";

export const dynamic = "force-dynamic";

export default async function TracePage({
  searchParams,
}: {
  searchParams: Promise<{ issuer_id?: string; issuer?: string; cutoff?: string; node_key?: string }>;
}) {
  const params = await searchParams;
  const issuer = params.issuer_id ?? params.issuer ?? "";
  const nodeKey = params.node_key?.trim() || "";

  const { data: bundle, error } = await loadAuthed("/research/trace", async (opts) => {
    const [trace, quick] = await Promise.all([
      issuer
        ? api.getTrace(
            {
              issuer_id: issuer,
              cutoff: params.cutoff || undefined,
              node_key: nodeKey || undefined,
            },
            opts,
          )
        : Promise.resolve(null),
      !issuer
        ? api.getRankings({ strategy_id: DASHBOARD_STRATEGY_ID, universe: "topt", limit: 12 }, opts).catch(() => null)
        : Promise.resolve(null),
    ]);
    return { trace, quickIssuers: quick?.rows ?? [] };
  });

  const data = bundle?.trace ?? null;
  const quickIssuers = bundle?.quickIssuers ?? [];

  return (
    <section aria-labelledby="trace-heading" className="space-y-3 sm:space-y-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <div>
          <h1 id="trace-heading" className="text-xl font-bold tracking-tight text-white sm:text-2xl">
            Vintages &amp; Raw Provenance
          </h1>
          <p className="mt-0.5 text-xs text-muted-foreground">
            Trace any (company, factor) from the served query layer down to immutable source captures
          </p>
        </div>
      </div>

      <form
        method="get"
        action="/research/trace"
        className="space-y-2.5 rounded-2xl border border-border/80 bg-card/95 p-3.5 text-xs"
        data-testid="trace-issuer-picker"
      >
        {nodeKey && <input type="hidden" name="node_key" value={nodeKey} />}
        {quickIssuers.length > 0 && (
          <div className="flex items-center gap-1.5 overflow-x-auto no-scrollbar pb-0.5 sm:flex-wrap">
            {quickIssuers.map((d) => {
              const { ticker } = splitIssuerLabel(d.label);
              return (
                <Link
                  key={d.issuer_id}
                  prefetch={false}
                  href={`/research/trace?issuer_id=${encodeURIComponent(d.issuer_id)}&cutoff=${encodeURIComponent(d.cutoff_at)}${nodeKey ? `&node_key=${encodeURIComponent(nodeKey)}` : ""}`}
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
              placeholder="Paste ticker, CIK, or issuer ID…"
              className="min-h-[42px] w-full rounded-xl border border-border bg-background/80 pl-9 pr-3 py-1.5 font-mono text-base text-white placeholder:text-muted-foreground focus:border-accent sm:min-h-[36px] sm:text-xs"
            />
          </div>
          <button
            type="submit"
            className="min-h-[42px] shrink-0 rounded-xl bg-accent px-4 py-2 text-xs font-semibold text-white transition hover:bg-accent-hover active:opacity-85 sm:min-h-[36px]"
          >
            Inspect
          </button>
        </div>
      </form>

      {error && <ReadStateNotice state={{ kind: "error", message: error }} />}
      {!issuer && quickIssuers.length === 0 && <ReadStateNotice state={{ kind: "empty" }} />}
      {data && !data.available && <ReadStateNotice state={{ kind: "unavailable", reason: data.reason ?? "trace_not_found" }} />}

      {data?.available && (
        <div className="space-y-4">
          <TraceVintageExplorer trace={data} />
          <div className="space-y-1.5">
            <h2 className="px-0.5 text-sm font-semibold text-white">Active Snapshot Input Vector</h2>
            <TraceInputsTable
              nodeValues={data.node_values ?? []}
              lineageResultId={data.lineage_result_id ?? null}
              lineageInputs={data.lineage_inputs as never}
              mode="lineage"
            />
          </div>
        </div>
      )}
    </section>
  );
}
