"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { IconSearch, IconX } from "@/components/icons";

/**
 * Single-border mobile inset grouped list with optional instant client-side search.
 * Children should set `data-filter-text` on each direct row item when search is enabled.
 */
export function MobileListShell({
  children,
  placeholder,
  emptyLabel = "No matching items",
  className = "",
}: {
  children: ReactNode;
  placeholder?: string;
  emptyLabel?: string;
  className?: string;
}) {
  const listRef = useRef<HTMLDivElement>(null);
  const [query, setQuery] = useState("");
  const [counts, setCounts] = useState<{ shown: number; total: number } | null>(null);

  useEffect(() => {
    if (!placeholder) return;
    const container = listRef.current;
    if (!container) return;
    const items = Array.from(container.children).filter(
      (el): el is HTMLElement => el instanceof HTMLElement && !el.hasAttribute("data-empty-filter"),
    );
    const trimmed = query.trim().toLowerCase();
    if (!trimmed) {
      let cleared = 0;
      for (const el of items) {
        if (el.hidden) {
          el.hidden = false;
          cleared += 1;
        }
      }
      if (cleared > 0 || counts !== null) setCounts(null);
      return;
    }
    let shown = 0;
    for (const el of items) {
      const hay = (el.getAttribute("data-filter-text") ?? el.textContent ?? "").toLowerCase();
      const match = hay.includes(trimmed);
      el.hidden = !match;
      if (match) shown += 1;
    }
    setCounts({ shown, total: items.length });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [query, placeholder]);

  return (
    <div className={`space-y-2 ${className}`}>
      {placeholder && (
        <div className="relative flex items-center">
          <IconSearch className="pointer-events-none absolute left-3 h-4 w-4 text-muted-foreground" />
          <input
            type="search"
            inputMode="search"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder={placeholder}
            aria-label={placeholder}
            className="min-h-[40px] w-full rounded-xl border border-border/80 bg-card/90 py-1.5 pl-9 pr-16 text-base text-foreground placeholder:text-muted-foreground focus:border-accent sm:text-sm"
          />
          <div className="absolute right-2 flex items-center gap-1">
            {counts && (
              <span aria-live="polite" className="font-mono text-[10px] text-muted-foreground">
                {counts.shown}/{counts.total}
              </span>
            )}
            {query && (
              <button
                type="button"
                aria-label="Clear search"
                onClick={() => setQuery("")}
                className="inline-flex h-7 w-7 items-center justify-center rounded-full text-muted-foreground hover:bg-muted hover:text-white"
              >
                <IconX className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        </div>
      )}
      <div
        ref={listRef}
        className="divide-y divide-border/60 overflow-hidden rounded-2xl border border-border/80 bg-card/95"
      >
        {children}
        {counts && counts.shown === 0 && (
          <div data-empty-filter="true" className="px-4 py-6 text-center text-xs text-muted-foreground">
            {emptyLabel}
          </div>
        )}
      </div>
    </div>
  );
}
