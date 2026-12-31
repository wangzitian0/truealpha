"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState, type ComponentType, type SVGProps } from "react";
import {
  IconBacktests,
  IconChevronRight,
  IconCoverage,
  IconHoldings,
  IconLibrary,
  IconMore,
  IconRankings,
  IconThemes,
  IconTrace,
  IconX,
} from "@/components/icons";

type NavItem = {
  href: string;
  label: string;
  shortLabel: string;
  description: string;
  Icon: ComponentType<SVGProps<SVGSVGElement>>;
};

export const PRIMARY_RESEARCH_LINKS: readonly NavItem[] = [
  { href: "/research/rankings", label: "Rankings", shortLabel: "Rankings", description: "Three-tier valuation gap", Icon: IconRankings },
  { href: "/research/themes", label: "Themes", shortLabel: "Themes", description: "Segment revenue purity", Icon: IconThemes },
  { href: "/research/holdings", label: "Holdings", shortLabel: "Holdings", description: "ETF N-PORT look-through", Icon: IconHoldings },
  { href: "/research/backtest", label: "Backtests", shortLabel: "Backtests", description: "PIT strategy validation", Icon: IconBacktests },
];

export const SECONDARY_RESEARCH_LINKS: readonly NavItem[] = [
  { href: "/research/library", label: "Library", shortLabel: "Library", description: "Research cards, reports & notes", Icon: IconLibrary },
  { href: "/research/coverage", label: "Coverage", shortLabel: "Coverage", description: "Macro rates & panel coverage", Icon: IconCoverage },
  { href: "/research/trace", label: "Trace", shortLabel: "Trace", description: "Filing & metric lineage", Icon: IconTrace },
];

const ALL_LINKS = [...PRIMARY_RESEARCH_LINKS, ...SECONDARY_RESEARCH_LINKS];
const LAST_SECTION_KEY = "ta_last_section";

function isActivePath(pathname: string, href: string): boolean {
  return pathname === href || pathname.startsWith(`${href}/`);
}

export function ResearchNav() {
  const pathname = usePathname();
  const [moreOpen, setMoreOpen] = useState(false);

  const secondaryActive = SECONDARY_RESEARCH_LINKS.some((link) => isActivePath(pathname, link.href));

  useEffect(() => {
    setMoreOpen(false);
    const matched = ALL_LINKS.find((link) => isActivePath(pathname, link.href));
    if (matched) {
      try {
        window.sessionStorage.setItem(
          LAST_SECTION_KEY,
          JSON.stringify({ href: matched.href, label: matched.shortLabel }),
        );
      } catch {
        // Ignore storage errors in restricted contexts.
      }
    }
  }, [pathname]);

  useEffect(() => {
    if (!moreOpen) return;
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") setMoreOpen(false);
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [moreOpen]);

  return (
    <nav
      aria-label="Research sections"
      className="max-md:fixed max-md:inset-x-0 max-md:bottom-0 max-md:z-40 md:flex md:flex-wrap md:items-center md:gap-1.5 md:rounded-2xl md:border md:border-border/80 md:bg-card/80 md:p-1.5"
    >
      {moreOpen && (
        <button
          type="button"
          aria-label="Close more navigation"
          onClick={() => setMoreOpen(false)}
          className="fixed inset-0 z-30 bg-black/60 backdrop-blur-[2px] md:hidden"
        />
      )}

      <div className="max-md:relative max-md:z-40 max-md:grid max-md:grid-cols-5 max-md:items-stretch max-md:gap-0.5 max-md:border-t max-md:border-border/90 max-md:bg-[#0b0f1a]/94 max-md:pb-[max(0.35rem,env(safe-area-inset-bottom,0px))] max-md:pl-[max(0.5rem,env(safe-area-inset-left,0px))] max-md:pr-[max(0.5rem,env(safe-area-inset-right,0px))] max-md:pt-1 max-md:backdrop-blur-xl md:contents">
        {PRIMARY_RESEARCH_LINKS.map(({ href, label, shortLabel, Icon }) => {
          const current = isActivePath(pathname, href);
          return (
            <Link
              key={href}
              href={href}
              aria-current={current ? "page" : undefined}
              className={
                current
                  ? "relative flex min-h-[48px] flex-col items-center justify-center gap-0.5 rounded-xl px-1 py-1.5 text-[10px] font-semibold text-accent-hover transition active:opacity-75 md:min-h-0 md:flex-row md:gap-2 md:border md:border-accent/45 md:bg-accent/15 md:px-3.5 md:py-2 md:text-sm md:text-white md:shadow-sm"
                  : "relative flex min-h-[48px] flex-col items-center justify-center gap-0.5 rounded-xl px-1 py-1.5 text-[10px] font-medium text-muted-foreground transition hover:text-white active:opacity-75 md:min-h-0 md:flex-row md:gap-2 md:border md:border-transparent md:px-3.5 md:py-2 md:text-sm md:text-gray-300 md:hover:bg-card-elevated/80"
              }
            >
              {current && (
                <span
                  aria-hidden="true"
                  className="absolute top-0.5 h-0.5 w-6 rounded-full bg-accent md:hidden"
                />
              )}
              <Icon className="h-[22px] w-[22px] shrink-0 md:h-4 md:w-4" />
              <span className="max-w-full truncate leading-tight md:hidden">{shortLabel}</span>
              <span className="hidden whitespace-nowrap md:inline">{label}</span>
            </Link>
          );
        })}

        <button
          type="button"
          aria-expanded={moreOpen}
          aria-controls="research-more-sheet"
          onClick={() => setMoreOpen((prev) => !prev)}
          className={
            moreOpen || secondaryActive
              ? "relative flex min-h-[48px] flex-col items-center justify-center gap-0.5 rounded-xl px-1 py-1.5 text-[10px] font-semibold text-accent-hover transition active:opacity-75 md:hidden"
              : "relative flex min-h-[48px] flex-col items-center justify-center gap-0.5 rounded-xl px-1 py-1.5 text-[10px] font-medium text-muted-foreground transition hover:text-white active:opacity-75 md:hidden"
          }
        >
          {secondaryActive && !moreOpen && (
            <span aria-hidden="true" className="absolute top-0.5 h-0.5 w-6 rounded-full bg-accent" />
          )}
          <IconMore className="h-[22px] w-[22px] shrink-0" />
          <span className="leading-tight">More</span>
        </button>
      </div>

      <div
        id="research-more-sheet"
        className={
          moreOpen
            ? "ios-sheet-enter fixed inset-x-3 bottom-[calc(4.5rem+env(safe-area-inset-bottom,0px))] z-50 rounded-2xl border border-border bg-[#151a2b]/96 p-2 shadow-2xl shadow-black/75 backdrop-blur-2xl md:static md:contents"
            : "max-md:hidden md:contents"
        }
      >
        <div className="mb-1 flex items-center justify-between border-b border-border/70 px-3 pb-1.5 pt-1 md:hidden">
          <span className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">More Research</span>
          <button
            type="button"
            aria-label="Close menu"
            onClick={() => setMoreOpen(false)}
            className="inline-flex h-8 w-8 items-center justify-center rounded-full bg-muted/80 text-gray-300 active:opacity-75"
          >
            <IconX className="h-4 w-4" />
          </button>
        </div>
        <div className="flex flex-col gap-1 md:contents">
          {SECONDARY_RESEARCH_LINKS.map(({ href, label, description, Icon }) => {
            const current = isActivePath(pathname, href);
            return (
              <Link
                key={href}
                href={href}
                aria-current={current ? "page" : undefined}
                className={
                  current
                    ? "flex min-h-[52px] items-center gap-3 rounded-xl border border-accent/40 bg-accent/15 px-3 py-2.5 text-sm font-semibold text-white transition active:opacity-80 md:min-h-0 md:gap-2 md:border-accent/45 md:px-3.5 md:py-2 md:shadow-sm"
                    : "flex min-h-[52px] items-center gap-3 rounded-xl border border-transparent px-3 py-2.5 text-sm font-medium text-gray-200 transition hover:bg-card-elevated/80 hover:text-white active:opacity-80 md:min-h-0 md:gap-2 md:px-3.5 md:py-2 md:text-gray-300"
                }
              >
                <span
                  className={
                    current
                      ? "flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-accent/25 text-accent-hover md:h-auto md:w-auto md:bg-transparent"
                      : "flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-muted/70 text-gray-300 md:h-auto md:w-auto md:bg-transparent"
                  }
                >
                  <Icon className="h-5 w-5 md:h-4 md:w-4" />
                </span>
                <span className="flex min-w-0 flex-1 flex-col md:flex-none">
                  <span className="whitespace-nowrap">{label}</span>
                  <span className="text-xs font-normal text-muted-foreground md:hidden">{description}</span>
                </span>
                <IconChevronRight className="h-4 w-4 shrink-0 text-muted-foreground md:hidden" />
              </Link>
            );
          })}
        </div>
      </div>
    </nav>
  );
}
