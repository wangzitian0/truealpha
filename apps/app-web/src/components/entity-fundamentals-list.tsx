"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import type { Schemas } from "@/client/api";
import { formatNumberMagnitude, formatRatio, formatUsdMagnitude } from "@/client/format";
import { IconChevronRight, IconX } from "@/components/icons";
import { confidenceDotClass } from "@/components/label-utils";

type NodeValue = Schemas["TraceNodeValueDto"];

const FRIENDLY_LABELS: Record<string, string> = {
  revenue: "Revenue",
  gross_profit: "Gross Profit",
  total_assets: "Total Assets",
  stockholders_equity: "Stockholders Equity",
  tangible_common_equity: "Tangible Common Equity",
  pre_provision_profit: "Pre-Provision Profit",
  employees_total: "Employees",
  shares_outstanding: "Shares Outstanding",
  last_close: "Market Close",
  market_cap: "Market Cap",
  gross_profit_per_employee: "Gross Profit / Employee",
  capital_adjusted_labor_efficiency_v1: "Capital-Adjusted Labor Eff.",
};

const MONETARY_KEYS = new Set([
  "revenue",
  "gross_profit",
  "total_assets",
  "stockholders_equity",
  "tangible_common_equity",
  "pre_provision_profit",
  "market_cap",
  "gross_profit_per_employee",
  "capital_adjusted_labor_efficiency_v1",
]);

function friendlyName(key: string): string {
  return FRIENDLY_LABELS[key] ?? key.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}

function formatNodeVal(node: NodeValue): string {
  if (!node.value) return "—";
  if (MONETARY_KEYS.has(node.node_key) || node.unit?.toUpperCase() === "USD") {
    return formatUsdMagnitude(node.value) ?? node.value;
  }
  const unit = node.unit && node.unit.toLowerCase() !== "count" ? ` ${node.unit}` : "";
  return `${formatNumberMagnitude(node.value) ?? node.value}${unit}`;
}

export function EntityFundamentalsList({
  issuerId,
  cutoffAt,
  nodeValues,
}: {
  issuerId: string;
  cutoffAt?: string | null;
  nodeValues: readonly NodeValue[];
}) {
  const [selected, setSelected] = useState<NodeValue | null>(null);

  useEffect(() => {
    if (!selected) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setSelected(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [selected]);

  if (nodeValues.length === 0) return null;

  const traceHref = cutoffAt
    ? `/research/trace?issuer_id=${encodeURIComponent(issuerId)}&cutoff=${encodeURIComponent(cutoffAt)}`
    : `/research/trace?issuer_id=${encodeURIComponent(issuerId)}`;

  return (
    <>
      <div className="divide-y divide-border/60 overflow-hidden rounded-2xl border border-border/80 bg-card/95">
        {nodeValues.slice(0, 12).map((node, idx) => {
          const conf = confidenceDotClass(node.confidence);
          return (
            <button
              key={`${node.node_key}-${node.period ?? idx}`}
              type="button"
              onClick={() => setSelected(node)}
              className="flex min-h-[56px] w-full items-center justify-between gap-3 px-4 py-2.5 text-left transition hover:bg-card-elevated/70 active:bg-card-elevated"
            >
              <div className="min-w-0 flex-1">
                <div className="truncate text-sm font-medium text-white">{friendlyName(node.node_key)}</div>
                <div className="mt-0.5 font-mono text-[11px] text-muted-foreground">
                  {node.period ? `Period ${node.period}` : "No period"}
                  {node.availability_status && node.availability_status !== "available"
                    ? ` · ${node.availability_status}`
                    : ""}
                </div>
              </div>
              <div className="flex shrink-0 items-center gap-2.5">
                <div className="text-right">
                  <div className="font-mono text-sm font-semibold tabular-nums text-white">{formatNodeVal(node)}</div>
                  {node.confidence && (
                    <div className="mt-0.5 inline-flex items-center gap-1 font-mono text-[10px] text-muted-foreground">
                      <span className={`h-1.5 w-1.5 rounded-full ${conf.className}`} />
                      <span>{formatRatio(node.confidence)}</span>
                    </div>
                  )}
                </div>
                <IconChevronRight className="h-4 w-4 text-muted-foreground" />
              </div>
            </button>
          );
        })}
      </div>

      {selected && (
        <div
          className="fixed inset-0 z-50 flex items-end justify-center sm:items-center sm:p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="evidence-sheet-title"
        >
          <button
            type="button"
            aria-label="Close evidence sheet"
            onClick={() => setSelected(null)}
            className="fixed inset-0 bg-black/65 backdrop-blur-[2px]"
          />
          <div className="ios-sheet-enter relative z-10 w-full max-w-md rounded-t-3xl border border-border bg-[#151a2b]/98 p-5 pb-[max(1.25rem,env(safe-area-inset-bottom,0px))] shadow-2xl shadow-black/80 sm:rounded-2xl sm:pb-5">
            <div className="mx-auto mb-3 h-1 w-10 rounded-full bg-border sm:hidden" aria-hidden="true" />
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <h3 id="evidence-sheet-title" className="text-base font-semibold text-white">
                  {friendlyName(selected.node_key)}
                </h3>
                <p className="mt-0.5 font-mono text-[11px] text-muted-foreground">{selected.node_key}</p>
              </div>
              <button
                type="button"
                aria-label="Close"
                onClick={() => setSelected(null)}
                className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-muted text-gray-300 hover:text-white"
              >
                <IconX className="h-4 w-4" />
              </button>
            </div>

            <dl className="mt-4 divide-y divide-border/60 rounded-xl border border-border/70 bg-background/50 px-3.5 text-xs">
              <div className="flex items-center justify-between gap-3 py-2.5">
                <dt className="text-muted-foreground">Value</dt>
                <dd className="font-mono text-sm font-semibold text-white">{formatNodeVal(selected)}</dd>
              </div>
              <div className="flex items-center justify-between gap-3 py-2.5">
                <dt className="text-muted-foreground">Period</dt>
                <dd className="font-mono text-gray-200">{selected.period || "—"}</dd>
              </div>
              <div className="flex items-center justify-between gap-3 py-2.5">
                <dt className="text-muted-foreground">Confidence</dt>
                <dd className="inline-flex items-center gap-1.5 font-mono text-gray-200">
                  <span className={`h-2 w-2 rounded-full ${confidenceDotClass(selected.confidence).className}`} />
                  <span>{selected.confidence ? formatRatio(selected.confidence) : "—"}</span>
                </dd>
              </div>
              <div className="flex items-center justify-between gap-3 py-2.5">
                <dt className="text-muted-foreground">Status</dt>
                <dd className="font-mono text-gray-200">{selected.availability_status || "—"}</dd>
              </div>
              {(selected.reason_codes?.length ?? 0) > 0 && (
                <div className="flex items-start justify-between gap-3 py-2.5">
                  <dt className="text-muted-foreground">Notes</dt>
                  <dd className="text-right font-mono text-[11px] text-amber-300">{selected.reason_codes!.join(", ")}</dd>
                </div>
              )}
            </dl>

            <div className="mt-4 flex items-center gap-2">
              <Link
                href={traceHref}
                onClick={() => setSelected(null)}
                className="inline-flex min-h-[44px] flex-1 items-center justify-center rounded-xl bg-accent px-4 py-2 text-xs font-semibold text-white transition hover:bg-accent-hover active:opacity-85"
              >
                View Full Filing Lineage →
              </Link>
              <button
                type="button"
                onClick={() => setSelected(null)}
                className="inline-flex min-h-[44px] items-center justify-center rounded-xl border border-border bg-card px-4 py-2 text-xs font-medium text-gray-200 hover:border-accent"
              >
                Done
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
