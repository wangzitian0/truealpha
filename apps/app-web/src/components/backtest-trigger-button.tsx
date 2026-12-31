"use client";

import { useState } from "react";
import { api } from "@/client/api";
import { IconPlay } from "@/components/icons";

export function BacktestTriggerButton() {
  const [statusText, setStatusText] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function onTrigger() {
    setBusy(true);
    setStatusText(null);
    try {
      const res = await api.triggerBacktest({});
      setStatusText(`Queued backtest (${res.run_key})`);
    } catch (err) {
      setStatusText(err instanceof Error ? err.message : "Trigger failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex flex-col items-stretch gap-1 sm:items-end">
      <button
        type="button"
        onClick={onTrigger}
        disabled={busy}
        className="inline-flex min-h-[42px] items-center justify-center gap-1.5 rounded-xl border border-sky-700/70 bg-sky-950/60 px-3.5 py-2 text-xs font-semibold text-sky-300 transition hover:bg-sky-900/70 active:opacity-80 disabled:opacity-50 sm:min-h-0 sm:py-1.5"
      >
        <IconPlay className="h-3.5 w-3.5" />
        <span>{busy ? "Queuing…" : "Run Backtest"}</span>
      </button>
      {statusText && <span className="font-mono text-[11px] text-gray-300">{statusText}</span>}
    </div>
  );
}
