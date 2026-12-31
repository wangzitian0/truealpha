"use client";

import { useEffect, useState, type ReactNode } from "react";
import { IconPlay, IconX } from "@/components/icons";

/**
 * Keeps manual pipeline trigger controls accessible in one tap from the Operations header
 * without pushing the system health grid off Screen 1.
 * Children remain mounted in SSR DOM so unit checks still verify all controls.
 */
export function TriggerRunSheet({ children }: { children: ReactNode }) {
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
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        className="inline-flex min-h-[36px] shrink-0 items-center gap-1.5 rounded-full bg-accent px-3.5 py-1.5 text-xs font-semibold text-white shadow-sm transition hover:bg-accent-hover active:opacity-85 sm:min-h-0"
      >
        <IconPlay className="h-3.5 w-3.5" />
        <span>Trigger Run</span>
      </button>

      <div
        className={
          open
            ? "fixed inset-0 z-50 flex items-end justify-center sm:items-center sm:p-4"
            : "hidden"
        }
        aria-hidden={!open}
      >
        {open && (
          <button
            type="button"
            aria-label="Close trigger panel"
            onClick={() => setOpen(false)}
            className="fixed inset-0 bg-black/65 backdrop-blur-[2px]"
          />
        )}
        <div
          role={open ? "dialog" : undefined}
          aria-modal={open ? "true" : undefined}
          aria-label="Trigger pipeline run"
          className="ios-sheet-enter relative z-10 w-full max-w-lg rounded-t-3xl border border-border bg-[#151a2b]/98 p-5 pb-[max(1.25rem,env(safe-area-inset-bottom,0px))] shadow-2xl shadow-black/80 sm:rounded-2xl sm:pb-5"
        >
          <div className="mx-auto mb-3 h-1 w-10 rounded-full bg-border sm:hidden" aria-hidden="true" />
          <div className="mb-4 flex items-center justify-between gap-2">
            <div>
              <h2 className="text-base font-semibold text-white">Trigger Pipeline Run</h2>
              <p className="text-xs text-muted-foreground">Queue a manual Dagster run on Staging/Operations.</p>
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
          {children}
        </div>
      </div>
    </>
  );
}
