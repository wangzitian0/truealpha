"use client";

import { useState } from "react";
import type { BacktestValuation as BacktestValuationRecord } from "@/client/api";
import { formatRatio } from "@/client/format";

interface Props {
  valuationsMonthly: BacktestValuationRecord[];
  valuationsDaily: BacktestValuationRecord[];
}

export function BacktestChart({ valuationsMonthly, valuationsDaily }: Props) {
  const [resolution, setResolution] = useState<"both" | "1M" | "1D">("both");
  const [activeTab, setActiveTab] = useState<"nav" | "drawdown">("nav");

  const allVals = [
    ...(resolution !== "1D" ? valuationsMonthly : []),
    ...(resolution !== "1M" ? valuationsDaily : []),
  ];
  if (allVals.length === 0) {
    return <div className="rounded-2xl border border-border bg-card p-8 text-center text-sm text-muted-foreground">No valuation data available</div>;
  }

  const benchmark = activeTab === "nav" ? valuationsDaily.filter((v) => v.benchmark_cum_nav !== null) : [];
  const plotted = [
    ...allVals.map((v) => Number(activeTab === "nav" ? v.cum_nav : v.drawdown)),
    ...benchmark.map((v) => Number(v.benchmark_cum_nav)),
  ];
  const minNav = Math.min(...plotted);
  const maxNav = Math.max(...plotted);
  const rangeNav = Math.max(maxNav - minNav, 0.01);

  const width = 800;
  const height = 320;
  const pad = 40;
  const toX = (idx: number, total: number) => pad + (idx / Math.max(total - 1, 1)) * (width - 2 * pad);
  const toY = (val: number) => height - pad - ((val - minNav) / rangeNav) * (height - 2 * pad);

  const renderPath = (data: BacktestValuationRecord[], color: string, sw = 2, val: (d: BacktestValuationRecord) => number = (d) => Number(activeTab === "nav" ? d.cum_nav : d.drawdown)) =>
    data.length ? <path d={`M ${data.map((d, i) => `${toX(i, data.length)},${toY(val(d))}`).join(" L ")}`} fill="none" stroke={color} strokeWidth={sw} strokeLinecap="round" strokeLinejoin="round" /> : null;

  return (
    <div className="rounded-2xl border border-border/80 bg-card/90 p-4 sm:p-5">
      <div className="mb-4 flex flex-col gap-3 sm:flex-row sm:flex-wrap sm:items-center sm:justify-between">
        <div className="ios-segmented w-full sm:w-auto" role="group" aria-label="Chart series">
          {([["nav", "Cumulative NAV"], ["drawdown", "Underwater Drawdown"]] as const).map(([tab, label]) => (
            <button
              key={tab}
              type="button"
              onClick={() => setActiveTab(tab)}
              className={`flex-1 rounded-lg px-3 py-1.5 text-xs font-semibold transition sm:flex-none ${activeTab === tab ? "bg-accent text-white shadow-sm" : "text-muted-foreground hover:text-white"}`}
            >
              {label}
            </button>
          ))}
        </div>
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className="text-muted-foreground">Resolution:</span>
          <div className="ios-segmented" role="group" aria-label="Chart resolution">
            {([["both", "Both (Overlay)"], ["1M", "Month ends"], ["1D", "Daily"]] as const).map(([res, label]) => (
              <button
                key={res}
                type="button"
                onClick={() => setResolution(res)}
                className={`whitespace-nowrap rounded-lg px-2.5 py-1 text-xs font-medium transition ${resolution === res ? "bg-primary text-white" : "text-muted-foreground hover:text-white"}`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>
      </div>
      <div className="relative overflow-x-auto">
        <svg viewBox={`0 0 ${width} ${height}`} className="h-auto w-full min-w-[320px]">
          {[minNav, minNav + rangeNav * 0.5, maxNav].map((yVal, idx) => <line key={idx} x1={pad} y1={toY(yVal)} x2={width - pad} y2={toY(yVal)} stroke="#262e42" strokeDasharray="4 4" />)}
          <text x={pad} y={toY(maxNav) - 8} fill="#94a3b8" fontSize="11">{formatRatio(maxNav) ?? String(maxNav)}</text>
          <text x={pad} y={toY(minNav) + 16} fill="#94a3b8" fontSize="11">{formatRatio(minNav) ?? String(minNav)}</text>
          {resolution !== "1D" && renderPath(valuationsMonthly, "#3b82f6", 2.5)}
          {resolution !== "1M" && renderPath(valuationsDaily, "#10b981", 1.5)}
          {renderPath(benchmark, "#94a3b8", 1.5, (d) => Number(d.benchmark_cum_nav))}
        </svg>
      </div>

      <div className="mt-3 flex flex-wrap items-center justify-center gap-x-6 gap-y-2 text-xs text-muted-foreground">
        {resolution !== "1D" && (
          <div className="flex items-center gap-2"><span className="h-2 w-4 rounded bg-blue-500" /><span>Strategy, month ends</span></div>
        )}
        {resolution !== "1M" && (
          <div className="flex items-center gap-2"><span className="h-2 w-4 rounded bg-emerald-500" /><span>Strategy, daily</span></div>
        )}
        {benchmark.length > 0 && (
          <div className="flex items-center gap-2"><span className="h-2 w-4 rounded bg-slate-400" /><span>Benchmark, daily</span></div>
        )}
      </div>
    </div>
  );
}
