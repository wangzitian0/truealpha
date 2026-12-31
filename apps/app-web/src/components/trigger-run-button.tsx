"use client";

import { useState } from "react";
import { api, ApiError } from "@/client/api";
import { UNIVERSES } from "@/contracts/environmentContract.generated";

export function TriggerRunButton() {
  const [kind, setKind] = useState<"capture" | "deepening">("capture");
  const [universe, setUniverse] = useState<string>(UNIVERSES[0]?.key ?? "topt");
  const [forceFetch, setForceFetch] = useState(false);
  const [state, setState] = useState<
    | { kind: "idle" }
    | { kind: "submitting" }
    | { kind: "accepted"; runKey: string; forced: boolean; jobName: string }
    | { kind: "failed"; message: string }
  >({ kind: "idle" });

  async function submit() {
    setState({ kind: "submitting" });
    try {
      const body = await api.triggerPipeline({
        kind,
        universe,
        force_fetch: kind === "capture" ? forceFetch : false,
      });
      setState({ kind: "accepted", runKey: body.run_key, forced: body.force_fetch === true, jobName: body.job_name });
    } catch (error) {
      setState({
        kind: "failed",
        message: error instanceof ApiError ? error.detail : error instanceof Error ? error.message : String(error),
      });
    }
  }

  return (
    <div className="flex w-full min-w-0 max-w-full flex-col gap-2.5 sm:w-auto sm:flex-row sm:flex-wrap sm:items-center sm:gap-3">
      <div className="grid min-w-0 max-w-full grid-cols-1 gap-2 sm:flex sm:flex-wrap sm:items-center sm:gap-2">
        <select
          aria-label="Trigger job kind"
          value={kind}
          onChange={(event) => setKind(event.target.value as "capture" | "deepening")}
          disabled={state.kind === "submitting"}
          className="min-h-[44px] w-full max-w-full min-w-0 rounded-xl border border-border bg-card px-3 py-2 text-base text-gray-200 focus:border-accent sm:min-h-0 sm:w-auto sm:text-sm"
        >
          <option value="capture">Universe capture</option>
          <option value="deepening">Deepen uncertain cells</option>
        </select>
        <select
          aria-label="Target universe"
          value={universe}
          onChange={(event) => setUniverse(event.target.value)}
          disabled={state.kind === "submitting"}
          className="min-h-[44px] w-full max-w-full min-w-0 rounded-xl border border-border bg-card px-3 py-2 text-base text-gray-200 focus:border-accent sm:min-h-0 sm:w-auto sm:text-sm"
        >
          {UNIVERSES.map((u) => (
            <option key={u.key} value={u.key}>
              {u.key} ({u.label})
            </option>
          ))}
        </select>
      </div>
      <button
        type="button"
        onClick={submit}
        disabled={state.kind === "submitting"}
        className="min-h-[44px] w-full rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white transition hover:bg-accent-hover active:opacity-85 disabled:opacity-50 sm:min-h-0 sm:w-auto"
      >
        {state.kind === "submitting" ? "Requesting…" : kind === "deepening" ? "Queue deepening" : "Trigger a run now"}
      </button>
      {kind === "capture" && (
        <label className="flex min-h-[40px] flex-wrap items-center gap-2 text-sm text-gray-300">
          <input
            type="checkbox"
            checked={forceFetch}
            onChange={(event) => setForceFetch(event.target.checked)}
            disabled={state.kind === "submitting"}
            className="h-4 w-4 accent-accent"
          />
          <span>Force a fresh vendor fetch</span>
          <span className="text-xs text-muted-foreground">(skips the 12-hour reuse window; spends vendor calls)</span>
        </label>
      )}
      {state.kind === "accepted" && (
        <span role="status" className="text-sm text-emerald-300">
          Accepted ({state.jobName}) — the sensor launches <code>{state.runKey}</code> within ~30s
          {state.forced ? " with a forced fetch of every obligation" : ""}.
        </span>
      )}
      {state.kind === "failed" && (
        <span role="status" className="text-sm text-red-300">
          {state.message}
        </span>
      )}
    </div>
  );
}
