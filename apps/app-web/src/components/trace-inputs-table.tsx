import type { CSSProperties } from "react";
import type { Schemas } from "@/client/api";
import { formatNumberMagnitude, formatRatio } from "@/client/format";

export type TraceNodeValue = Schemas["TraceNodeValueDto"];

export interface TraceLineageInput {
  key: string;
  value?: string | null;
  period?: string | null;
  knowable_at?: string | null;
  accession?: string | null;
  source?: string | null;
}

const NR = "not recorded";

export function TraceInputsTable({
  nodeValues,
  lineageResultId = null,
  lineageInputs = [],
  mode,
}: {
  nodeValues: readonly TraceNodeValue[];
  lineageResultId?: string | null;
  lineageInputs?: readonly TraceLineageInput[];
  mode?: "lineage" | "nodes";
}) {
  const resolvedMode: "lineage" | "nodes" = mode ?? (lineageInputs.length > 0 ? "lineage" : "nodes");
  const rows: TraceLineageInput[] =
    resolvedMode === "lineage"
      ? [...lineageInputs]
      : nodeValues.map((n) => ({
          key: n.node_key,
          value: n.value ? `${formatNumberMagnitude(n.value) ?? n.value}${n.unit ? ` ${n.unit}` : ""}` : null,
          period: n.period ?? null,
          knowable_at: n.confidence ? formatRatio(n.confidence) : null,
          accession: n.availability_status,
          source: (n.reason_codes ?? []).join(", ") || null,
        }));
  const colHeaders = [
    "Input",
    "Value",
    "Period",
    resolvedMode === "lineage" ? "Knowable at" : "Confidence",
    resolvedMode === "lineage" ? "Accession" : "Availability",
    "Source",
  ] as const;
  const colVars: CSSProperties = {};
  const varRecord = colVars as Record<string, string>;
  colHeaders.forEach((label, idx) => {
    varRecord[`--th-${idx + 1}`] = JSON.stringify(label);
  });
  return (
    <>
      {resolvedMode === "lineage" && (
        <p className="mt-1 text-xs text-muted-foreground">{`Core result: ${lineageResultId ?? NR}.`}</p>
      )}
      <div className="ta-table-shell mt-2 overflow-hidden rounded-xl border border-border/70 bg-background/40" data-mobile-view="cards">
        <div className="ta-table-scroll" tabIndex={0} role="region" aria-label={resolvedMode === "lineage" ? "Trace lineage inputs" : "Metric forest nodes"}>
          <table className="w-full text-left text-xs" data-testid="trace-inputs" style={colVars}>
            <thead className="bg-card-elevated text-muted-foreground">
              <tr>
                {colHeaders.map((h, i) => (
                  <th key={h} scope="col" className={i < colHeaders.length - 1 ? "px-3 py-2 pr-4 font-medium" : "px-3 py-2 font-medium"}>
                    {h}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="font-mono text-gray-200">
              {rows.map((r) => (
                <tr key={`${r.key}-${r.period ?? ""}`} data-input={r.key} className="border-t border-border/70">
                  <td className="px-3 py-2 pr-4 font-medium text-white">{r.key}</td>
                  <td data-field="value" className="px-3 py-2 pr-4 tabular-nums">{r.value ? (formatNumberMagnitude(r.value.split(" ")[0]) ? `${formatNumberMagnitude(r.value.split(" ")[0])}${r.value.includes(" ") ? ` ${r.value.split(" ").slice(1).join(" ")}` : ""}` : r.value) : NR}</td>
                  <td data-field="period" className="px-3 py-2 pr-4">{r.period || NR}</td>
                  <td data-field="knowable_at" className="px-3 py-2 pr-4">{r.knowable_at || NR}</td>
                  <td data-field="accession" className="px-3 py-2 pr-4">{r.accession || NR}</td>
                  <td data-field="source" className="px-3 py-2 text-muted-foreground">{r.source || NR}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </>
  );
}
