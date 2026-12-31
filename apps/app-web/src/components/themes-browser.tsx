"use client";

import { useState, type ReactNode } from "react";

export interface ThemeGroupView {
  themeId: string;
  theme: string;
  meta: string;
  runId: string;
  count: number;
  mobileList: ReactNode;
  desktopTable: ReactNode;
  pagination?: ReactNode;
}

/**
 * Interactive single-theme focus switcher so mobile users browse one theme ranking at a time
 * while all groups remain in SSR DOM for tests and desktop scanning.
 */
export function ThemesBrowser({ groups }: { groups: readonly ThemeGroupView[] }) {
  const [selectedId, setSelectedId] = useState<string>(groups[0]?.themeId ?? "");

  if (groups.length === 0) return null;

  return (
    <div className="space-y-4">
      {groups.length > 1 && (
        <div className="ios-segmented flex w-full overflow-x-auto no-scrollbar sm:w-fit" role="tablist" aria-label="Theme selector">
          {groups.map((g) => {
            const active = g.themeId === selectedId;
            return (
              <button
                key={g.themeId}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => setSelectedId(g.themeId)}
                className={
                  active
                    ? "inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg bg-accent/20 px-3 py-1.5 text-xs font-semibold text-white ring-1 ring-inset ring-accent/50"
                    : "inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg px-3 py-1.5 text-xs font-medium text-muted-foreground hover:bg-card-elevated hover:text-white"
                }
              >
                <span>{g.theme}</span>
                <span className="rounded-full bg-muted px-1.5 py-0.5 font-mono text-[10px] leading-none text-muted-foreground">
                  {g.count}
                </span>
              </button>
            );
          })}
        </div>
      )}

      {groups.map((g) => {
        const active = g.themeId === selectedId;
        return (
          <div
            key={g.themeId}
            className={active ? "space-y-3" : "hidden md:block md:space-y-3"}
          >
            <div className="flex flex-wrap items-baseline justify-between gap-2">
              <h2 className="text-base font-semibold text-white sm:text-lg">{g.theme}</h2>
              <span
                className="font-mono text-[11px] text-muted-foreground"
                title={g.runId}
                data-evidence="true"
              >
                {g.meta}
              </span>
            </div>
            <div className="md:hidden">{g.mobileList}</div>
            <div className="hidden md:block">{g.desktopTable}</div>
            {g.pagination}
          </div>
        );
      })}
    </div>
  );
}
