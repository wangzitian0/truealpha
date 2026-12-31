"use client";

import { useEffect, useState } from "react";
import type { PegConventionCell } from "@/client/api";
import { formatCell, formatRatio, formatUsdMagnitude } from "@/client/format";
import { PEG_CONVENTION_LABELS, PEG_GROWTH_CONVENTIONS, type PegGrowthConvention } from "@/client/strategy";
import { StatBox } from "@/components/entity-stat-card";
import { IconChevronDown } from "@/components/icons";
import { formatSignedPercent, shortPegConvention } from "@/components/label-utils";

export function EntityHeroScorecard({
  initialConvention,
  basisLabel,
  rank,
  valuationGap,
  currentMultiple,
  targetMultiple,
  laborEfficiency,
  fallbackPeg,
  fallbackPegReasons,
  pegConventions,
}: {
  initialConvention: PegGrowthConvention;
  basisLabel: string;
  rank?: number | null;
  valuationGap?: string | null;
  currentMultiple?: string | null;
  targetMultiple?: string | null;
  laborEfficiency?: string | null;
  fallbackPeg?: string | null;
  fallbackPegReasons?: readonly string[] | null;
  pegConventions?: Record<string, PegConventionCell>;
}) {
  const [convention, setConvention] = useState<PegGrowthConvention>(initialConvention);
  const [menuOpen, setMenuOpen] = useState(false);

  useEffect(() => {
    setConvention(initialConvention);
  }, [initialConvention]);

  useEffect(() => {
    if (!menuOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setMenuOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [menuOpen]);

  const activePegCell = pegConventions?.[convention];
  const pegVal = activePegCell ? activePegCell.peg : fallbackPeg;
  const pegReasons = (activePegCell ? activePegCell.reason_codes : fallbackPegReasons) ?? [];

  const pegDisplay =
    pegVal != null
      ? formatCell(formatRatio(pegVal))
      : pegReasons.length > 0
        ? pegReasons.join(", ")
        : convention === "historical_cagr"
          ? formatCell(null)
          : "unsourced";

  return (
    <div className="space-y-2">
      <div className="flex items-center justify-between gap-2">
        <span className="text-[11px] font-medium text-muted-foreground">Key Valuation Scorecard</span>
        <div className="relative">
          <button
            type="button"
            onClick={() => setMenuOpen((v) => !v)}
            aria-expanded={menuOpen}
            aria-haspopup="menu"
            data-testid="entity-peg-switcher"
            className="inline-flex min-h-[34px] items-center gap-1 rounded-full border border-border bg-card-elevated/90 px-2.5 py-1 text-[11px] font-medium text-gray-200 transition hover:border-accent hover:text-white sm:min-h-[28px]"
          >
            <span className="text-muted-foreground">PEG:</span>
            <span className="font-semibold text-white">{shortPegConvention(convention)}</span>
            <IconChevronDown className={`h-3 w-3 text-muted-foreground transition ${menuOpen ? "rotate-180" : ""}`} />
          </button>
          {menuOpen && (
            <>
              <button
                type="button"
                aria-label="Close PEG menu"
                onClick={() => setMenuOpen(false)}
                className="fixed inset-0 z-20 cursor-default"
              />
              <div
                role="menu"
                className="absolute right-0 z-30 mt-1.5 w-48 rounded-xl border border-border bg-[#151a2b]/98 p-1 shadow-xl shadow-black/70 backdrop-blur-xl"
              >
                {PEG_GROWTH_CONVENTIONS.map((c) => {
                  const active = c === convention;
                  const cell = pegConventions?.[c];
                  return (
                    <button
                      key={c}
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        setConvention(c);
                        setMenuOpen(false);
                      }}
                      className={`flex w-full items-center justify-between gap-2 rounded-lg px-3 py-2 text-left text-xs transition ${
                        active
                          ? "bg-accent/20 font-semibold text-white"
                          : "font-medium text-gray-300 hover:bg-card-elevated"
                      }`}
                    >
                      <span>{PEG_CONVENTION_LABELS[c]}</span>
                      <span className="font-mono text-[10px] text-muted-foreground">
                        {cell?.peg != null ? formatRatio(cell.peg) : "—"}
                      </span>
                    </button>
                  );
                })}
              </div>
            </>
          )}
        </div>
      </div>

      <div className="grid grid-cols-2 gap-2.5 lg:grid-cols-4">
        <StatBox
          label={`Gap (${basisLabel})${rank != null ? ` · #${rank}` : ""}`}
          value={formatSignedPercent(valuationGap)}
        />
        <StatBox
          label={`Current → Target ${basisLabel}`}
          value={`${formatCell(formatRatio(currentMultiple))}x → ${formatCell(formatRatio(targetMultiple))}x`}
        />
        <StatBox
          label="Labor Efficiency"
          value={formatCell(formatUsdMagnitude(laborEfficiency))}
        />
        <StatBox
          label={`PEG (${shortPegConvention(convention)})${activePegCell?.peg_rank != null ? ` · #${activePegCell.peg_rank}` : ""}`}
          value={pegDisplay}
        />
      </div>
    </div>
  );
}
