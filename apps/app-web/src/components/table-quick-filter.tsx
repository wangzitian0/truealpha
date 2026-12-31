"use client";

import { useEffect, useRef, useState } from "react";
import { IconCards, IconSearch, IconTable, IconX } from "@/components/icons";

interface TableQuickFilterProps {
  placeholder?: string;
  enableViewToggle?: boolean;
  defaultMobileView?: "cards" | "table";
}

export function TableQuickFilter({
  placeholder,
  enableViewToggle = true,
  defaultMobileView = "cards",
}: TableQuickFilterProps) {
  const rootRef = useRef<HTMLDivElement>(null);
  const [query, setQuery] = useState("");
  const [mobileView, setMobileView] = useState<"cards" | "table">(defaultMobileView);
  const [counts, setCounts] = useState<{ shown: number; total: number } | null>(null);

  useEffect(() => {
    const shell = rootRef.current?.closest<HTMLElement>(".ta-table-shell");
    if (!shell) return;
    shell.setAttribute("data-mobile-view", mobileView);
  }, [mobileView]);

  useEffect(() => {
    if (!placeholder) return;
    const shell = rootRef.current?.closest<HTMLElement>(".ta-table-shell");
    const tbody = shell?.querySelector("tbody");
    if (!tbody) return;
    const rows = Array.from(tbody.rows);
    const trimmed = query.trim().toLowerCase();
    if (!trimmed) {
      let cleared = 0;
      for (const row of rows) {
        if (row.hidden) {
          row.hidden = false;
          cleared += 1;
        }
      }
      if (cleared > 0 || counts !== null) {
        setCounts({ shown: rows.length, total: rows.length });
      }
      return;
    }
    let shown = 0;
    for (const row of rows) {
      const match = (row.textContent ?? "").toLowerCase().includes(trimmed);
      row.hidden = !match;
      if (match) shown += 1;
    }
    setCounts({ shown, total: rows.length });
    // Intentionally depend only on query and placeholder so initial mount avoids touching tbody rows when query is empty.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [query, placeholder]);

  if (!placeholder && !enableViewToggle) return null;

  return (
    <div
      ref={rootRef}
      className={`flex flex-wrap items-center justify-between gap-2 border-b border-border/70 bg-card-elevated/40 px-3 py-2 ${
        !placeholder ? "sm:hidden" : ""
      }`}
    >
      {placeholder ? (
        <div className="relative flex min-w-0 flex-1 items-center sm:max-w-xs">
          <IconSearch className="pointer-events-none absolute left-3 h-4 w-4 text-muted-foreground" />
          <input
            type="search"
            inputMode="search"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder={placeholder}
            aria-label={placeholder}
            className="w-full rounded-xl border border-border/90 bg-background/70 py-1.5 pl-9 pr-9 text-base text-foreground placeholder:text-muted-foreground focus:border-accent sm:text-xs"
          />
          {query && (
            <button
              type="button"
              aria-label="Clear filter"
              onClick={() => setQuery("")}
              className="absolute right-1.5 inline-flex h-7 w-7 items-center justify-center rounded-full text-muted-foreground hover:bg-muted hover:text-white"
            >
              <IconX className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
      ) : (
        <span className="text-[11px] font-medium uppercase tracking-wider text-muted-foreground sm:hidden">
          View
        </span>
      )}

      <div className="flex shrink-0 items-center gap-2">
        {placeholder && query.trim() && counts && (
          <span
            aria-live="polite"
            className="font-mono text-[11px] text-muted-foreground"
          >
            {counts.shown} / {counts.total}
          </span>
        )}
        {enableViewToggle && (
          <div className="ios-segmented p-0.5 sm:hidden" role="group" aria-label="Mobile table layout">
            <button
              type="button"
              aria-pressed={mobileView === "cards"}
              onClick={() => setMobileView("cards")}
              className={
                mobileView === "cards"
                  ? "inline-flex items-center gap-1 rounded-md bg-accent/20 px-2.5 py-1 text-[11px] font-semibold text-accent-hover"
                  : "inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-medium text-muted-foreground"
              }
            >
              <IconCards className="h-3.5 w-3.5" />
              <span>Cards</span>
            </button>
            <button
              type="button"
              aria-pressed={mobileView === "table"}
              onClick={() => setMobileView("table")}
              className={
                mobileView === "table"
                  ? "inline-flex items-center gap-1 rounded-md bg-accent/20 px-2.5 py-1 text-[11px] font-semibold text-accent-hover"
                  : "inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-medium text-muted-foreground"
              }
            >
              <IconTable className="h-3.5 w-3.5" />
              <span>Table</span>
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
