"use client";

import Link from "next/link";
import { useMemo, useState } from "react";
import type { FactorCategoryGroup, FactorForestNode, FactorTree } from "@/client/api";
import { formatRatio } from "@/client/format";
import { formatFactorValue, formulaOpBadgeClass } from "@/components/factor-format";
import { IconChevronDown, IconChevronRight, IconSearch, IconX } from "@/components/icons";
import { compactReasonLabel, confidenceDotClass } from "@/components/label-utils";

function nodeMatchesQuery(node: FactorForestNode, q: string): boolean {
  const hay = [node.label, node.short_label, node.node_key, node.formula_display ?? "", ...(node.tags ?? [])]
    .join(" ")
    .toLowerCase();
  if (hay.includes(q)) return true;
  return (node.children ?? []).some((ch) => nodeMatchesQuery(ch, q));
}

function ForestNodeRow({
  node,
  depth,
  issuerId,
  cutoffAt,
  expandedMap,
  toggleExpand,
  query,
}: {
  node: FactorForestNode;
  depth: number;
  issuerId: string;
  cutoffAt?: string | null;
  expandedMap: Record<string, boolean>;
  toggleExpand: (key: string) => void;
  query: string;
}) {
  const hasChildren = (node.children?.length ?? 0) > 0;
  const expandKey = `${depth}:${node.node_key}`;
  const isExpanded = query.trim().length > 0 || (expandedMap[expandKey] ?? depth < 2);
  const conf = confidenceDotClass(node.confidence);
  const formattedVal = formatFactorValue(node.value, node.value_kind, node.node_key);
  const traceHref = cutoffAt
    ? `/research/trace?issuer_id=${encodeURIComponent(issuerId)}&node_key=${encodeURIComponent(node.node_key)}&cutoff=${encodeURIComponent(cutoffAt)}`
    : `/research/trace?issuer_id=${encodeURIComponent(issuerId)}&node_key=${encodeURIComponent(node.node_key)}`;
  const rankHref = `/research/rankings?factor_key=${encodeURIComponent(node.node_key)}`;

  return (
    <div className={depth > 0 ? "border-t border-border/35" : ""}>
      <div
        className={`flex flex-col gap-2 py-2.5 pr-3 transition hover:bg-card-elevated/45 sm:flex-row sm:items-center sm:justify-between ${
          depth === 0 ? "bg-background/30 pl-3" : ""
        }`}
        style={{ paddingLeft: depth > 0 ? `${Math.min(depth * 18 + 12, 84)}px` : undefined }}
      >
        <div className="flex min-w-0 flex-1 items-start gap-2">
          {hasChildren ? (
            <button
              type="button"
              onClick={() => toggleExpand(expandKey)}
              aria-expanded={isExpanded}
              aria-label={`${isExpanded ? "Collapse" : "Expand"} ${node.label}`}
              className="mt-0.5 inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-white"
            >
              {isExpanded ? <IconChevronDown className="h-3.5 w-3.5" /> : <IconChevronRight className="h-3.5 w-3.5" />}
            </button>
          ) : (
            <span className="mt-1.5 inline-flex h-4 w-6 shrink-0 items-center justify-center text-muted-foreground/40">
              <span className="h-1.5 w-1.5 rounded-full bg-current" />
            </span>
          )}

          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className={`text-xs ${depth === 0 ? "font-semibold text-white" : "font-medium text-gray-100"}`}>
                {node.label}
              </span>
              {node.formula_op && (
                <span className={`rounded px-1.5 py-0.5 font-mono text-[9px] font-semibold ring-1 ring-inset ${formulaOpBadgeClass(node.formula_op)}`}>
                  {node.formula_op}
                </span>
              )}
              {node.node_kind === "categorical" && (
                <span className="rounded bg-sky-500/15 px-1.5 py-0.5 font-mono text-[9px] uppercase text-sky-300">
                  enum
                </span>
              )}
              {node.node_kind === "input" && (
                <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-[9px] uppercase text-muted-foreground">
                  leaf
                </span>
              )}
            </div>
            <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 font-mono text-[10px] text-muted-foreground">
              {node.formula_display && <span className="truncate">{node.formula_display}</span>}
              {node.period && <span>· {node.period}</span>}
              {(node.history_periods_count ?? 0) > 1 && <span>· {node.history_periods_count}p</span>}
            </div>
          </div>
        </div>

        <div className="flex shrink-0 items-center justify-between gap-2 pl-8 sm:justify-end sm:pl-0">
          <div className="text-left sm:text-right">
            <div className={`font-mono text-xs font-semibold tabular-nums ${node.value != null ? "text-white" : "text-muted-foreground"}`}>
              {node.value != null
                ? formattedVal
                : (node.reason_codes?.length ?? 0) > 0
                  ? compactReasonLabel(node.reason_codes)
                  : "—"}
            </div>
            {node.confidence && (
              <div className="mt-0.5 inline-flex items-center gap-1 font-mono text-[10px] text-muted-foreground">
                <span aria-hidden="true" className={`h-1.5 w-1.5 rounded-full ${conf.className}`} />
                <span>{formatRatio(node.confidence)}</span>
              </div>
            )}
          </div>

          <div className="flex items-center gap-1">
            {node.rankable && (
              <Link
                href={rankHref}
                prefetch={false}
                className="rounded-lg border border-border/80 bg-card/80 px-2 py-1 font-mono text-[10px] font-medium text-gray-300 transition hover:border-accent hover:text-white"
              >
                Rank →
              </Link>
            )}
            <Link
              href={traceHref}
              prefetch={false}
              className="rounded-lg border border-accent/35 bg-accent/10 px-2 py-1 font-mono text-[10px] font-medium text-accent-hover transition hover:bg-accent/20 hover:text-white"
            >
              Raw →
            </Link>
          </div>
        </div>
      </div>

      {hasChildren && isExpanded && (
        <div>
          {(node.children ?? [])
            .filter((ch) => !query.trim() || nodeMatchesQuery(ch, query.trim().toLowerCase()))
            .map((child) => (
              <ForestNodeRow
                key={`${depth + 1}-${child.node_key}`}
                node={child}
                depth={depth + 1}
                issuerId={issuerId}
                cutoffAt={cutoffAt}
                expandedMap={expandedMap}
                toggleExpand={toggleExpand}
                query={query}
              />
            ))}
        </div>
      )}
    </div>
  );
}

export function EntityFactorForest({
  issuerId,
  cutoffAt,
  trees,
  groups,
}: {
  issuerId: string;
  cutoffAt?: string | null;
  trees: readonly FactorTree[];
  groups: readonly FactorCategoryGroup[];
}) {
  const [selectedCategory, setSelectedCategory] = useState<string>("all");
  const [query, setQuery] = useState("");
  const [expandedMap, setExpandedMap] = useState<Record<string, boolean>>({});
  const [allExpanded, setAllExpanded] = useState<boolean>(false);

  const visibleTrees = useMemo(() => {
    const q = query.trim().toLowerCase();
    return trees
      .filter((t) => selectedCategory === "all" || t.category_id === selectedCategory)
      .map((t) => ({
        ...t,
        roots: q ? (t.roots ?? []).filter((r) => nodeMatchesQuery(r, q)) : (t.roots ?? []),
      }))
      .filter((t) => t.roots.length > 0);
  }, [trees, selectedCategory, query]);

  const toggleExpand = (key: string) => {
    setExpandedMap((prev) => ({ ...prev, [key]: !(prev[key] ?? true) }));
  };

  const handleToggleAll = () => {
    const next = !allExpanded;
    setAllExpanded(next);
    const updated: Record<string, boolean> = {};
    const walk = (nodes: readonly FactorForestNode[], depth: number) => {
      for (const n of nodes) {
        if ((n.children?.length ?? 0) > 0) {
          updated[`${depth}:${n.node_key}`] = next;
          walk(n.children ?? [], depth + 1);
        }
      }
    };
    for (const t of trees) walk(t.roots ?? [], 0);
    setExpandedMap(updated);
  };

  if (trees.length === 0) return null;

  return (
    <div className="space-y-3" data-testid="entity-factor-forest">
      <div className="flex flex-col gap-2 rounded-2xl border border-border/80 bg-card/90 p-3">
        <div className="flex items-center gap-2 overflow-x-auto no-scrollbar pb-0.5 sm:flex-wrap">
          <button
            type="button"
            onClick={() => setSelectedCategory("all")}
            className={`shrink-0 whitespace-nowrap rounded-full border px-3 py-1 text-[11px] font-semibold transition ${
              selectedCategory === "all"
                ? "border-accent bg-accent/20 text-white"
                : "border-border bg-background/60 text-gray-300 hover:border-accent hover:text-white"
            }`}
          >
            All Trees ({trees.length})
          </button>
          {groups.map((g) => (
            <button
              key={g.category_id}
              type="button"
              onClick={() => setSelectedCategory(g.category_id)}
              className={`shrink-0 whitespace-nowrap rounded-full border px-3 py-1 text-[11px] font-medium transition ${
                selectedCategory === g.category_id
                  ? "border-accent bg-accent/20 font-semibold text-white"
                  : "border-border bg-background/60 text-gray-300 hover:border-accent hover:text-white"
              }`}
            >
              {g.short_label} ({g.factors?.length ?? 0})
            </button>
          ))}
        </div>

        <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
          <div className="relative flex min-w-0 flex-1 items-center">
            <IconSearch className="pointer-events-none absolute left-3 h-4 w-4 text-muted-foreground" />
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search factors, formulas, or tags…"
              aria-label="Search company factor forest"
              className="min-h-[38px] w-full rounded-xl border border-border bg-background/80 py-1.5 pl-9 pr-8 text-base text-white placeholder:text-muted-foreground focus:border-accent sm:min-h-[34px] sm:text-xs"
            />
            {query && (
              <button
                type="button"
                aria-label="Clear search"
                onClick={() => setQuery("")}
                className="absolute right-2 inline-flex h-6 w-6 items-center justify-center rounded-full text-muted-foreground hover:bg-muted hover:text-white"
              >
                <IconX className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
          <button
            type="button"
            onClick={handleToggleAll}
            className="min-h-[38px] shrink-0 rounded-xl border border-border bg-card-elevated px-3 py-1.5 text-xs font-medium text-gray-200 transition hover:border-accent hover:text-white sm:min-h-[34px]"
          >
            {allExpanded ? "Collapse All" : "Expand All"}
          </button>
        </div>
      </div>

      {visibleTrees.length === 0 ? (
        <p className="rounded-2xl border border-border/80 bg-card/85 p-5 text-center text-xs text-muted-foreground">
          No factor trees match the active filter.
        </p>
      ) : (
        <div className="grid grid-cols-1 gap-3 xl:grid-cols-2">
          {visibleTrees.map((tree) => (
            <article
              key={tree.tree_key}
              data-testid={`factor-tree-${tree.tree_key}`}
              className="overflow-hidden rounded-2xl border border-border/80 bg-card/95"
            >
              <header className="flex items-start justify-between gap-2 border-b border-border/70 bg-card-elevated/60 px-4 py-3">
                <div className="min-w-0">
                  <h3 className="text-sm font-semibold text-white">{tree.title}</h3>
                  <p className="mt-0.5 text-[11px] text-muted-foreground">{tree.subtitle}</p>
                </div>
                <div className="flex shrink-0 flex-col items-end gap-1">
                  <span className="rounded-full bg-background/70 px-2 py-0.5 font-mono text-[10px] text-gray-300">
                    {tree.available_count}/{tree.node_count} populated
                  </span>
                  {tree.applicability_note && (
                    <span
                      className={`rounded-full px-2 py-0.5 text-[9px] font-semibold uppercase tracking-wide ${
                        tree.applicability_note === "Active branch"
                          ? "bg-emerald-500/15 text-emerald-300"
                          : tree.applicable
                            ? "bg-muted text-muted-foreground"
                            : "bg-amber-500/15 text-amber-300"
                      }`}
                    >
                      {tree.applicability_note}
                    </span>
                  )}
                </div>
              </header>
              <div className="divide-y divide-border/50">
                {(tree.roots ?? []).map((root) => (
                  <ForestNodeRow
                    key={root.node_key}
                    node={root}
                    depth={0}
                    issuerId={issuerId}
                    cutoffAt={cutoffAt}
                    expandedMap={expandedMap}
                    toggleExpand={toggleExpand}
                    query={query}
                  />
                ))}
              </div>
            </article>
          ))}
        </div>
      )}
    </div>
  );
}
