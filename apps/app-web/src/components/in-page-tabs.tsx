"use client";

import { useState, type ReactNode } from "react";

export interface InPageTabItem {
  id: string;
  label: string;
  count?: number;
  content: ReactNode;
}

/**
 * Sticky single-row segmented sub-view switcher.
 * All panels remain mounted in SSR HTML (hidden when inactive) so server-side tests and
 * instant 0ms tab switching both work seamlessly.
 */
export function InPageTabs({
  tabs,
  defaultTab,
  ariaLabel,
  sticky = true,
  className = "",
}: {
  tabs: readonly InPageTabItem[];
  defaultTab?: string;
  ariaLabel: string;
  sticky?: boolean;
  className?: string;
}) {
  const initialId = defaultTab && tabs.some((t) => t.id === defaultTab) ? defaultTab : (tabs[0]?.id ?? "");
  const [activeId, setActiveId] = useState(initialId);

  if (tabs.length === 0) return null;

  return (
    <div className={`space-y-3 ${className}`}>
      <div
        className={
          sticky
            ? "sticky top-[calc(3rem+env(safe-area-inset-top,0px))] z-20 -mx-1 bg-background/92 px-1 py-1.5 backdrop-blur-md sm:top-[calc(3.5rem+env(safe-area-inset-top,0px))]"
            : "py-0.5"
        }
      >
        <div
          role="tablist"
          aria-label={ariaLabel}
          className="ios-segmented flex w-full overflow-x-auto no-scrollbar sm:w-fit"
        >
          {tabs.map((tab) => {
            const active = tab.id === activeId;
            return (
              <button
                key={tab.id}
                type="button"
                role="tab"
                id={`tab-${tab.id}`}
                aria-selected={active}
                aria-controls={`panel-${tab.id}`}
                onClick={() => setActiveId(tab.id)}
                className={
                  active
                    ? "inline-flex shrink-0 flex-1 items-center justify-center gap-1 whitespace-nowrap rounded-lg bg-accent/20 px-2.5 py-1.5 text-[11px] font-semibold text-white ring-1 ring-inset ring-accent/50 transition sm:flex-none sm:gap-1.5 sm:px-3 sm:text-xs"
                    : "inline-flex shrink-0 flex-1 items-center justify-center gap-1 whitespace-nowrap rounded-lg px-2.5 py-1.5 text-[11px] font-medium text-muted-foreground transition hover:bg-card-elevated hover:text-white active:opacity-80 sm:flex-none sm:gap-1.5 sm:px-3 sm:text-xs"
                }
              >
                <span>{tab.label}</span>
                {typeof tab.count === "number" && (
                  <span
                    className={`rounded-full px-1.5 py-0.5 font-mono text-[10px] leading-none ${
                      active ? "bg-accent/30 text-accent-hover" : "bg-muted text-muted-foreground"
                    }`}
                  >
                    {tab.count}
                  </span>
                )}
              </button>
            );
          })}
        </div>
      </div>

      {tabs.map((tab) => {
        const active = tab.id === activeId;
        return (
          <div
            key={tab.id}
            role="tabpanel"
            id={`panel-${tab.id}`}
            aria-labelledby={`tab-${tab.id}`}
            hidden={!active}
            className={active ? "space-y-4" : "hidden"}
          >
            {tab.content}
          </div>
        );
      })}
    </div>
  );
}
