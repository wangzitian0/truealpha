"use client";

import Link from "next/link";
import { useEffect, useMemo, useState } from "react";
import type { FactorCategoryGroup } from "@/client/api";
import { PEG_CONVENTION_LABELS, PEG_GROWTH_CONVENTIONS, type PegGrowthConvention } from "@/client/strategy";
import { IconChevronDown, IconChevronRight, IconSearch, IconX } from "@/components/icons";
import { shortPegConvention } from "@/components/label-utils";

function buildRankingsHref(params: {
  universe: string;
  convention: string;
  factorKey: string;
  sortDir: string;
  q?: string;
  pageSize: number;
  cutoff?: string;
}): string {
  const sp = new URLSearchParams();
  sp.set("universe", params.universe);
  if (params.convention && params.convention !== "historical_cagr") sp.set("convention", params.convention);
  if (params.factorKey && params.factorKey !== "strategy_rank") sp.set("factor_key", params.factorKey);
  if (params.sortDir) sp.set("sort_dir", params.sortDir);
  if (params.q) sp.set("q", params.q);
  if (params.pageSize !== 25) sp.set("page_size", String(params.pageSize));
  if (params.cutoff) sp.set("cutoff", params.cutoff);
  return `/research/rankings?${sp.toString()}`;
}

export function FactorTreePicker({
  catalog,
  activeFactorKey,
  activeFactorLabel,
  sortDir,
  universe,
  convention,
  q,
  pageSize,
  cutoff,
}: {
  catalog: readonly FactorCategoryGroup[];
  activeFactorKey: string;
  activeFactorLabel: string;
  sortDir: string;
  universe: string;
  convention: PegGrowthConvention;
  q?: string;
  pageSize: number;
  cutoff?: string;
}) {
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const [pendingLabel, setPendingLabel] = useState<string | null>(null);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});

  useEffect(() => {
    setPendingLabel(null);
  }, [activeFactorKey, sortDir, universe]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  const totalFactors = useMemo(
    () => catalog.reduce((acc, g) => acc + (g.factors?.length ?? 0), 0),
    [catalog],
  );

  const activeCategory = useMemo(() => {
    for (const g of catalog) {
      if ((g.factors ?? []).some((f) => f.key === activeFactorKey)) return g.short_label;
    }
    return "Factor";
  }, [catalog, activeFactorKey]);

  const filteredGroups = useMemo(() => {
    const trimmed = search.trim().toLowerCase();
    if (!trimmed) return catalog;
    return catalog
      .map((g) => ({
        ...g,
        factors: (g.factors ?? []).filter((f) => {
          const hay = [f.label, f.short_label, f.key, f.formula_display ?? "", ...(f.tags ?? [])]
            .join(" ")
            .toLowerCase();
          return hay.includes(trimmed);
        }),
      }))
      .filter((g) => g.factors.length > 0);
  }, [catalog, search]);

  const nextSortDir = sortDir === "desc" ? "asc" : "desc";
  const toggleSortHref = buildRankingsHref({
    universe,
    convention,
    factorKey: activeFactorKey,
    sortDir: nextSortDir,
    q,
    pageSize,
    cutoff,
  });

  const displayLabel = pendingLabel ?? activeFactorLabel;

  return (
    <div className="relative flex min-w-0 flex-wrap items-center gap-1.5">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-haspopup="dialog"
        data-testid="factor-tree-picker-trigger"
        className="inline-flex min-h-[38px] max-w-full min-w-0 items-center gap-1.5 rounded-xl border border-accent/45 bg-accent/10 px-3 py-1.5 text-xs font-medium text-white transition hover:bg-accent/20 active:opacity-85 sm:min-h-[34px]"
      >
        <span className="shrink-0 text-[10px] font-semibold uppercase tracking-wide text-accent-hover">
          {activeCategory}
        </span>
        <span className="text-muted-foreground">/</span>
        <span className="truncate font-semibold">{displayLabel}</span>
        {totalFactors > 0 && (
          <span className="hidden shrink-0 rounded-full bg-background/60 px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground sm:inline">
            {totalFactors}
          </span>
        )}
        <IconChevronDown className={`h-3.5 w-3.5 shrink-0 text-accent-hover transition ${open ? "rotate-180" : ""}`} />
      </button>

      <Link
        href={toggleSortHref}
        prefetch={false}
        onClick={() => setPendingLabel(activeFactorLabel)}
        aria-label={`Sort ${nextSortDir === "desc" ? "descending" : "ascending"}`}
        className="inline-flex min-h-[38px] shrink-0 items-center gap-1 rounded-xl border border-border/90 bg-card/90 px-2.5 py-1.5 font-mono text-[11px] font-medium text-gray-200 transition hover:border-accent hover:text-white active:opacity-80 sm:min-h-[34px]"
      >
        <span>{sortDir === "desc" ? "↓ High–Low" : "↑ Low–High"}</span>
      </Link>

      {pendingLabel && (
        <span aria-live="polite" className="font-mono text-[10px] text-accent-hover">
          Updating…
        </span>
      )}

      {open && (
        <div
          className="fixed inset-0 z-50 flex items-end justify-center sm:absolute sm:inset-auto sm:top-full sm:left-0 sm:mt-1.5 sm:block sm:w-[540px]"
          role="dialog"
          aria-modal="true"
          aria-label="Factor taxonomy picker"
          data-testid="factor-tree-picker-dialog"
        >
          <button
            type="button"
            aria-label="Close factor picker"
            onClick={() => setOpen(false)}
            className="fixed inset-0 bg-black/65 backdrop-blur-[2px] sm:bg-transparent sm:backdrop-blur-none"
          />
          <div className="ios-sheet-enter relative z-10 flex max-h-[82vh] w-full flex-col rounded-t-3xl border border-border bg-[#121626]/98 shadow-2xl shadow-black/80 sm:max-h-[440px] sm:rounded-2xl">
            <div className="mx-auto mt-2.5 h-1 w-10 rounded-full bg-border sm:hidden" aria-hidden="true" />
            <div className="flex items-center justify-between gap-2 border-b border-border/70 px-4 py-3">
              <div className="min-w-0">
                <h2 className="text-sm font-semibold text-white">Factor Taxonomy ({totalFactors})</h2>
                <p className="text-[11px] text-muted-foreground">Pick any factor to rank the full universe on the server</p>
              </div>
              <button
                type="button"
                aria-label="Close"
                onClick={() => setOpen(false)}
                className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-muted text-gray-300 hover:text-white"
              >
                <IconX className="h-4 w-4" />
              </button>
            </div>

            <div className="border-b border-border/60 px-3 py-2">
              <div className="relative flex items-center">
                <IconSearch className="pointer-events-none absolute left-3 h-4 w-4 text-muted-foreground" />
                <input
                  type="search"
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                  placeholder="Search 100+ factors, tags, or formulas…"
                  aria-label="Search factors"
                  className="min-h-[40px] w-full rounded-xl border border-border bg-background/80 py-1.5 pl-9 pr-8 text-base text-white placeholder:text-muted-foreground focus:border-accent sm:min-h-[34px] sm:text-xs"
                />
                {search && (
                  <button
                    type="button"
                    aria-label="Clear factor search"
                    onClick={() => setSearch("")}
                    className="absolute right-2 inline-flex h-6 w-6 items-center justify-center rounded-full text-muted-foreground hover:bg-muted hover:text-white"
                  >
                    <IconX className="h-3.5 w-3.5" />
                  </button>
                )}
              </div>
            </div>

            <div className="flex-1 overflow-y-auto px-2 py-2 pb-[max(1rem,env(safe-area-inset-bottom,0px))] sm:pb-2">
              {filteredGroups.length === 0 ? (
                <p className="px-3 py-8 text-center text-xs text-muted-foreground">No matching factors</p>
              ) : (
                <div className="space-y-1.5">
                  {filteredGroups.map((group) => {
                    const isCollapsed = !search.trim() && Boolean(collapsed[group.category_id]);
                    return (
                      <div key={group.category_id} className="overflow-hidden rounded-xl border border-border/60 bg-background/40">
                        <button
                          type="button"
                          onClick={() =>
                            setCollapsed((prev) => ({
                              ...prev,
                              [group.category_id]: !prev[group.category_id],
                            }))
                          }
                          className="flex min-h-[38px] w-full items-center justify-between gap-2 px-3 py-2 text-left transition hover:bg-card-elevated/60"
                        >
                          <div className="flex min-w-0 items-center gap-2">
                            {isCollapsed ? (
                              <IconChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                            ) : (
                              <IconChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                            )}
                            <span className="truncate text-xs font-semibold text-white">{group.label}</span>
                          </div>
                          <span className="shrink-0 rounded-full bg-muted px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground">
                            {group.factors?.length ?? 0}
                          </span>
                        </button>
                        {!isCollapsed && (
                          <div className="divide-y divide-border/40 border-t border-border/50">
                            {(group.factors ?? []).map((f) => {
                              const active = f.key === activeFactorKey;
                              const href = buildRankingsHref({
                                universe,
                                convention,
                                factorKey: f.key,
                                sortDir: f.default_sort,
                                q,
                                pageSize,
                                cutoff,
                              });
                              return (
                                <Link
                                  key={f.key}
                                  href={href}
                                  prefetch={false}
                                  onClick={() => {
                                    setOpen(false);
                                    if (!active) setPendingLabel(f.label);
                                  }}
                                  className={`flex min-h-[44px] items-center justify-between gap-2 px-3.5 py-2 text-left transition ${
                                    active
                                      ? "bg-accent/20 text-white"
                                      : "text-gray-200 hover:bg-card-elevated/70 active:bg-card-elevated"
                                  }`}
                                >
                                  <div className="min-w-0 flex-1">
                                    <div className="flex flex-wrap items-center gap-1.5">
                                      <span className="text-xs font-semibold">{f.label}</span>
                                      {f.formula_op && (
                                        <span className="rounded bg-muted px-1 py-0.5 font-mono text-[9px] text-muted-foreground">
                                          {f.formula_op}
                                        </span>
                                      )}
                                      {!f.is_materialized && (
                                        <span className="rounded bg-amber-500/15 px-1 py-0.5 font-mono text-[9px] text-amber-300">
                                          computed
                                        </span>
                                      )}
                                    </div>
                                    {f.formula_display && (
                                      <div className="mt-0.5 truncate font-mono text-[10px] text-muted-foreground">
                                        {f.formula_display}
                                      </div>
                                    )}
                                  </div>
                                  <span className="shrink-0 font-mono text-[10px] text-muted-foreground">
                                    {f.default_sort === "asc" ? "↑ low" : "↓ high"}
                                  </span>
                                </Link>
                              );
                            })}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export function PegConventionMenu({
  convention,
  universe,
  factorKey,
  sortDir,
  q,
  pageSize,
  cutoff,
}: {
  convention: PegGrowthConvention;
  universe: string;
  factorKey: string;
  sortDir: string;
  q?: string;
  pageSize: number;
  cutoff?: string;
}) {
  const [open, setOpen] = useState(false);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  return (
    <div className="relative">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-haspopup="menu"
        className="inline-flex min-h-[38px] items-center gap-1 rounded-xl border border-border/90 bg-card/90 px-2.5 py-1.5 text-xs font-medium text-gray-200 transition hover:border-accent hover:text-white active:opacity-80 sm:min-h-[34px]"
      >
        <span className="text-muted-foreground">PEG:</span>
        <span className="font-semibold text-white">{shortPegConvention(convention)}</span>
        <IconChevronDown className={`h-3.5 w-3.5 text-muted-foreground transition ${open ? "rotate-180" : ""}`} />
      </button>
      {open && (
        <>
          <button
            type="button"
            aria-label="Close PEG menu"
            onClick={() => setOpen(false)}
            className="fixed inset-0 z-20 cursor-default"
          />
          <div
            role="menu"
            className="absolute right-0 z-30 mt-1.5 w-48 rounded-xl border border-border bg-[#151a2b]/98 p-1 shadow-xl shadow-black/70 backdrop-blur-xl"
          >
            {PEG_GROWTH_CONVENTIONS.map((c) => {
              const active = c === convention;
              const href = buildRankingsHref({
                universe,
                convention: c,
                factorKey,
                sortDir,
                q,
                pageSize,
                cutoff,
              });
              return (
                <Link
                  key={c}
                  role="menuitem"
                  href={href}
                  prefetch={false}
                  onClick={() => setOpen(false)}
                  className={
                    active
                      ? "block rounded-lg bg-accent/20 px-3 py-2 text-xs font-semibold text-white"
                      : "block rounded-lg px-3 py-2 text-xs font-medium text-gray-300 hover:bg-card-elevated"
                  }
                >
                  {PEG_CONVENTION_LABELS[c]}
                </Link>
              );
            })}
          </div>
        </>
      )}
    </div>
  );
}
