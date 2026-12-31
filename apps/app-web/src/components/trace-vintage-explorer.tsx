import Link from "next/link";
import type { TraceResponse } from "@/client/api";
import { formatCompactUtc, formatNumberMagnitude, formatShortSha } from "@/client/format";
import { formatFactorValue, formulaOpBadgeClass } from "@/components/factor-format";
import { ConfidenceBadge } from "@/components/read-state";

function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes)) return "—";
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${bytes} B`;
}

export function TraceVintageExplorer({ trace }: { trace: TraceResponse }) {
  const issuerId = trace.issuer_id;
  const selectedKey = trace.selected_node_key ?? null;
  const selectedMeta = trace.selected_node_meta ?? null;
  const availableNodes = trace.available_nodes ?? [];
  const consumedLeaves = trace.consumed_leaf_keys ?? [];
  const periodHistory = trace.node_period_history ?? [];
  const vintages = trace.observation_vintages ?? [];

  const nodeHref = (nk?: string | null) => {
    const sp = new URLSearchParams();
    sp.set("issuer_id", issuerId);
    if (trace.cutoff_at) sp.set("cutoff", trace.cutoff_at);
    if (nk) sp.set("node_key", nk);
    return `/research/trace?${sp.toString()}`;
  };

  return (
    <div className="space-y-3" data-testid="trace-vintage-explorer">
      {/* Header & Cross-Dimension Navigation */}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-border/80 bg-card/95 px-4 py-3 text-xs">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-semibold text-white">{trace.label}</span>
            {selectedMeta && (
              <span className="rounded-full bg-accent/20 px-2 py-0.5 text-[10px] font-semibold text-accent-hover">
                {selectedMeta.label}
              </span>
            )}
          </div>
          <div className="mt-0.5 font-mono text-[11px] text-muted-foreground">
            {trace.cutoff_at ? `Cutoff ${trace.cutoff_at.slice(0, 10)}` : ""}
            {trace.corpus_sha256 ? ` · Corpus ${formatShortSha(trace.corpus_sha256)}` : ""}
            <code data-evidence="true" className="sr-only">{issuerId}</code>
            <span data-evidence="true" className="sr-only">{trace.trace_id}</span>
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          {selectedKey && (
            <Link
              href={`/research/rankings?factor_key=${encodeURIComponent(selectedKey)}`}
              prefetch={false}
              className="rounded-full border border-border bg-card-elevated px-3 py-1 font-medium text-gray-200 hover:border-accent hover:text-white"
            >
              Rankings →
            </Link>
          )}
          <Link
            href={`/research/entities/${encodeURIComponent(issuerId)}`}
            prefetch={false}
            className="rounded-full border border-accent/40 bg-accent/10 px-3 py-1 font-medium text-accent-hover hover:bg-accent/20"
          >
            Entity Forest →
          </Link>
        </div>
      </div>

      {/* Factor / Field Selector Bar */}
      {availableNodes.length > 0 && (
        <div className="space-y-2 rounded-2xl border border-border/80 bg-card/90 p-3">
          <div className="flex items-center justify-between gap-2 px-0.5">
            <h2 className="text-xs font-semibold text-white">Inspect Factor or Raw Field</h2>
            <span className="font-mono text-[10px] text-muted-foreground">{availableNodes.length} fields</span>
          </div>
          <div className="flex items-center gap-1.5 overflow-x-auto no-scrollbar pb-0.5 sm:flex-wrap">
            <Link
              href={nodeHref(null)}
              prefetch={false}
              className={`shrink-0 whitespace-nowrap rounded-full border px-2.5 py-1 text-[11px] font-medium transition ${
                !selectedKey
                  ? "border-accent bg-accent/20 font-semibold text-white"
                  : "border-border bg-background/60 text-gray-300 hover:border-accent hover:text-white"
              }`}
            >
              All Inputs
            </Link>
            {availableNodes.map((n) => {
              const active = n.key === selectedKey;
              return (
                <Link
                  key={n.key}
                  href={nodeHref(n.key)}
                  prefetch={false}
                  className={`shrink-0 whitespace-nowrap rounded-full border px-2.5 py-1 text-[11px] font-medium transition ${
                    active
                      ? "border-accent bg-accent/20 font-semibold text-white"
                      : "border-border bg-background/60 text-gray-300 hover:border-accent hover:text-white"
                  }`}
                >
                  {n.short_label}
                </Link>
              );
            })}
          </div>
        </div>
      )}

      {/* Layer 1: Formula Decomposition & Served-Head Period History */}
      {selectedMeta && (
        <div className="space-y-2 rounded-2xl border border-border/80 bg-card/95 p-3.5 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase text-emerald-300">
                Layer 1 · Served Query Layer
              </span>
              <span className="font-semibold text-white">{selectedMeta.label}</span>
              {selectedMeta.formula_op && (
                <span className={`rounded px-1.5 py-0.5 font-mono text-[9px] font-semibold ring-1 ring-inset ${formulaOpBadgeClass(selectedMeta.formula_op)}`}>
                  {selectedMeta.formula_op}
                </span>
              )}
            </div>
            <code className="font-mono text-[10px] text-muted-foreground">{selectedMeta.key}</code>
          </div>

          {selectedMeta.formula_display && (
            <p className="rounded-xl border border-border/60 bg-background/60 px-3 py-2 font-mono text-[11px] text-gray-200">
              {selectedMeta.key} = {selectedMeta.formula_display}
            </p>
          )}

          {consumedLeaves.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
              <span className="text-[10px] uppercase tracking-wide text-muted-foreground">Consumed raw fields:</span>
              {consumedLeaves.map((fk) => (
                <span
                  key={fk}
                  className="rounded-full border border-border bg-card-elevated px-2 py-0.5 font-mono text-[10px] text-gray-200"
                >
                  {fk}
                </span>
              ))}
            </div>
          )}

          {periodHistory.length > 0 && (
            <div className="divide-y divide-border/50 overflow-hidden rounded-xl border border-border/60 bg-background/40">
              {periodHistory.map((p, idx) => (
                <div key={`${p.node_key}-${p.period ?? idx}`} className="flex items-center justify-between gap-2 px-3 py-2">
                  <span className="font-mono text-[11px] text-muted-foreground">{p.period ?? "Latest"}</span>
                  <div className="flex items-center gap-2">
                    <span className="font-mono text-xs font-semibold text-white">
                      {formatFactorValue(p.value, selectedMeta.value_kind, p.node_key)}
                    </span>
                    <ConfidenceBadge confidence={p.confidence} compact />
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Layer 2 & 3: Multi-Vintage Observations & Raw Fetch Pointers */}
      <div className="space-y-2" data-testid="trace-vintages-section">
        <div className="flex flex-wrap items-baseline justify-between gap-2 px-0.5">
          <div>
            <h2 className="text-sm font-semibold text-white">Version History &amp; Raw Source Records</h2>
            <p className="text-[11px] text-muted-foreground">
              Immutable captures from external sources separated from the served query layer
            </p>
          </div>
          <span className="font-mono text-[11px] text-muted-foreground">{vintages.length} vintage record(s)</span>
        </div>

        {vintages.length === 0 ? (
          <div className="rounded-2xl border border-border/80 bg-card/85 p-4 text-xs text-muted-foreground">
            No multi-vintage normalized observations matched this factor/field for the issuer.
          </div>
        ) : (
          <div className="space-y-2.5">
            {vintages.map((v, idx) => (
              <article
                key={`${v.observation_id}-${v.field_key}-${idx}`}
                data-testid="trace-vintage-card"
                data-active-vintage={v.is_active_in_served_head ? "true" : "false"}
                className={`rounded-2xl border p-3.5 text-xs ${
                  v.is_active_in_served_head
                    ? "border-emerald-500/45 bg-emerald-950/15"
                    : v.is_restatement
                      ? "border-amber-500/45 bg-amber-950/15"
                      : "border-border/80 bg-card/90"
                }`}
              >
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0 flex-1 space-y-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      {v.is_active_in_served_head ? (
                        <span className="rounded-full bg-emerald-500/20 px-2 py-0.5 text-[10px] font-semibold text-emerald-300 ring-1 ring-inset ring-emerald-500/40">
                          Active in Served Head
                        </span>
                      ) : (
                        <span className="rounded-full bg-muted px-2 py-0.5 text-[10px] font-medium text-gray-300">
                          Historical Vintage
                        </span>
                      )}
                      {v.is_restatement && (
                        <span className="rounded-full bg-amber-500/20 px-2 py-0.5 text-[10px] font-semibold text-amber-300 ring-1 ring-inset ring-amber-500/40">
                          Restatement
                        </span>
                      )}
                      {v.raw_source && (
                        <span className="rounded-full border border-border bg-background/70 px-2 py-0.5 font-mono text-[10px] text-gray-200">
                          {v.raw_source}
                        </span>
                      )}
                      <span className="font-mono text-[11px] font-semibold text-accent-hover">{v.field_key}</span>
                    </div>

                    <div className="flex flex-wrap items-baseline gap-2">
                      <span className="font-mono text-base font-bold text-white tabular-nums">
                        {formatNumberMagnitude(v.value) ?? v.value ?? "—"}
                        {v.currency ? ` ${v.currency}` : ""}
                      </span>
                      <span className="font-mono text-[11px] text-muted-foreground">
                        {[
                          v.valid_period ? `Period ${v.valid_period}` : null,
                          v.form ? `${v.form}${v.fiscal_year ? ` FY${v.fiscal_year}` : ""}${v.fiscal_period ? ` ${v.fiscal_period}` : ""}` : null,
                        ]
                          .filter(Boolean)
                          .join(" · ")}
                      </span>
                    </div>
                  </div>

                  <div className="flex shrink-0 items-center gap-2">
                    <ConfidenceBadge confidence={v.confidence} compact />
                    {v.freshness_state && (
                      <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground">
                        {v.freshness_state}
                      </span>
                    )}
                  </div>
                </div>

                <dl className="mt-2.5 grid grid-cols-1 gap-x-4 gap-y-1 border-t border-border/50 pt-2 font-mono text-[10px] text-muted-foreground sm:grid-cols-2 lg:grid-cols-4">
                  <div>
                    <dt className="inline uppercase">Knowable (PIT): </dt>
                    <dd className="inline text-gray-200">{formatCompactUtc(v.knowable_at)}</dd>
                  </div>
                  <div>
                    <dt className="inline uppercase">Recorded: </dt>
                    <dd className="inline text-gray-200">{formatCompactUtc(v.recorded_at)}</dd>
                  </div>
                  <div>
                    <dt className="inline uppercase">Parser: </dt>
                    <dd className="inline text-gray-200">{v.parser_version || "—"}</dd>
                  </div>
                  <div>
                    <dt className="inline uppercase">Mapping: </dt>
                    <dd className="inline text-gray-200">{v.mapping_version || "—"}</dd>
                  </div>
                </dl>

                {/* Raw Record Jump Box */}
                <div className="mt-2.5 space-y-1.5 rounded-xl border border-border/60 bg-background/55 p-2.5">
                  <div className="flex flex-wrap items-center justify-between gap-2 font-mono text-[10px]">
                    <div className="flex flex-wrap items-center gap-2 text-gray-300">
                      <span className="rounded bg-sky-500/15 px-1.5 py-0.5 font-semibold uppercase text-sky-300">
                        Raw Record
                      </span>
                      <span data-evidence="true">
                        {v.raw_fetch_id != null ? `raw.fetches:${v.raw_fetch_id}` : "no raw_fetch_id"}
                      </span>
                      {v.raw_byte_length != null && (
                        <span className="text-muted-foreground">{formatBytes(v.raw_byte_length)}</span>
                      )}
                      {v.raw_payload_sha256 && (
                        <span data-evidence="true" className="text-muted-foreground">
                          sha256:{v.raw_payload_sha256.slice(0, 12)}
                        </span>
                      )}
                      <span data-evidence="true" className="sr-only">{v.observation_id}</span>
                      <span data-evidence="true" className="sr-only">{v.source_vintage_id}</span>
                    </div>

                    {v.external_filing_url && (
                      <a
                        href={v.external_filing_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-sky-500/40 bg-sky-500/10 px-2 py-1 font-sans text-[11px] font-semibold text-sky-300 transition hover:bg-sky-500/20"
                      >
                        Open SEC EDGAR Filing ↗
                      </a>
                    )}
                  </div>

                  {v.evidence_quote && (
                    <blockquote className="border-l-2 border-accent/50 pl-2.5 text-[11px] leading-relaxed text-gray-300">
                      {v.evidence_quote}
                    </blockquote>
                  )}
                </div>
              </article>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
