"use client";

import type { CSSProperties } from "react";
import { useState } from "react";
import { api, ApiError, type ResearchCardSummary } from "@/client/api";
import { renderCardHtmlToPngBlob, triggerBlobDownload } from "@/client/card-png";

const CARD_COL_VARS = {
  "--th-1": '"Subject / Title"',
  "--th-2": '"Kind"',
  "--th-3": '"Renderer"',
  "--th-4": '"Cutoff"',
  "--th-5": '"Actions"',
} as CSSProperties;

export function LibraryCardsSection({ cards, total }: { cards: ResearchCardSummary[]; total: number }) {
  const [busyId, setBusyId] = useState<string | null>(null);
  const [previewTitle, setPreviewTitle] = useState<string | null>(null);
  const [previewHtml, setPreviewHtml] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function handleCardAction(card: ResearchCardSummary, mode: "preview" | "html" | "png") {
    setBusyId(`${card.card_id}:${mode}`);
    setError(null);
    try {
      const res = await api.exportCard({
        card_kind: card.card_kind as "company" | "comparison" | "ranking" | "etf" | "supply_chain" | "strategy_summary",
        issuer_id: card.subject_key,
        cutoff: card.cutoff_at,
        convention: card.convention,
        universe: card.universe,
        preset: null,
        format: "html",
        persist: false,
      });
      const html = res.rendered_html ?? "";
      if (!html) {
        throw new Error("Empty rendered HTML returned for this card.");
      }
      const base = `truealpha-${card.card_kind}-${card.subject_key.replace(/[^a-zA-Z0-9_-]+/g, "-")}`;
      if (mode === "preview") {
        setPreviewTitle(card.title || card.subject_label);
        setPreviewHtml(html);
      } else if (mode === "html") {
        triggerBlobDownload(new Blob([html], { type: "text/html;charset=utf-8" }), `${base}.html`);
      } else {
        const blob = await renderCardHtmlToPngBlob(html);
        triggerBlobDownload(blob, `${base}.png`);
      }
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : err instanceof Error ? err.message : "Card action failed");
    } finally {
      setBusyId(null);
    }
  }

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between gap-2 px-0.5">
        <h2 className="text-sm font-semibold text-white">Research Cards ({total})</h2>
        <span className="font-mono text-[11px] text-muted-foreground">1080×1440</span>
      </div>
      {error && <p className="rounded-xl border border-red-500/30 bg-red-950/30 px-3 py-2 text-xs text-red-200">{error}</p>}
      {previewHtml && (
        <div className="space-y-2 rounded-2xl border border-border bg-black/50 p-3">
          <div className="flex items-center justify-between gap-2">
            <span className="truncate text-xs font-medium text-gray-200">Preview: {previewTitle}</span>
            <button
              type="button"
              onClick={() => {
                setPreviewHtml(null);
                setPreviewTitle(null);
              }}
              className="shrink-0 rounded-lg border border-border bg-card px-3 py-1 text-xs text-gray-200 hover:border-accent"
            >
              Close
            </button>
          </div>
          <iframe
            title={previewTitle ?? "Research card preview"}
            srcDoc={previewHtml}
            sandbox=""
            className="h-[min(540px,70dvh)] w-full rounded-lg border border-border bg-white"
          />
        </div>
      )}
      {cards.length === 0 ? (
        <p className="rounded-2xl border border-border/80 bg-card/90 p-4 text-xs text-muted-foreground">
          No research cards found for the current filter.
        </p>
      ) : (
        <>
          {/* Mobile clean single-border cards with single-row actions */}
          <div className="divide-y divide-border/60 overflow-hidden rounded-2xl border border-border/80 bg-card/95 md:hidden">
            {cards.map((card) => (
              <div key={`${card.card_kind}:${card.subject_key}:${card.convention}:${card.card_id}`} className="space-y-2.5 p-3.5">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0 flex-1">
                    <div className="truncate text-sm font-semibold text-white">{card.subject_label}</div>
                    <div className="mt-0.5 truncate text-[11px] text-muted-foreground">{card.title}</div>
                  </div>
                  <span
                    className={`shrink-0 rounded-full px-2 py-0.5 font-mono text-[10px] ${
                      card.render_mode === "model_glm"
                        ? "bg-emerald-500/15 text-emerald-300"
                        : "bg-amber-500/15 text-amber-300"
                    }`}
                  >
                    {card.cutoff_at.slice(5, 10)}
                  </span>
                </div>
                <div className="grid grid-cols-3 gap-2">
                  <button
                    type="button"
                    onClick={() => handleCardAction(card, "preview")}
                    disabled={busyId !== null}
                    className="min-h-[38px] rounded-xl border border-border bg-background/60 px-2 text-xs font-medium text-gray-200 active:bg-card-elevated disabled:opacity-50"
                  >
                    {busyId === `${card.card_id}:preview` ? "…" : "Preview"}
                  </button>
                  <button
                    type="button"
                    onClick={() => handleCardAction(card, "html")}
                    disabled={busyId !== null}
                    className="min-h-[38px] rounded-xl border border-border bg-background/60 px-2 text-xs font-medium text-gray-200 active:bg-card-elevated disabled:opacity-50"
                  >
                    HTML
                  </button>
                  <button
                    type="button"
                    onClick={() => handleCardAction(card, "png")}
                    disabled={busyId !== null}
                    className="min-h-[38px] rounded-xl border border-accent/45 bg-accent/15 px-2 text-xs font-semibold text-accent-hover active:bg-accent/25 disabled:opacity-50"
                  >
                    {busyId === `${card.card_id}:png` ? "…" : "PNG"}
                  </button>
                </div>
              </div>
            ))}
          </div>

          {/* Desktop table */}
          <div className="hidden overflow-hidden rounded-2xl border border-border/80 bg-card/70 md:block">
            <div className="ta-table-scroll" tabIndex={0} role="region" aria-label="Governed Xiaohongshu cards">
              <table className="w-full text-left text-xs" style={CARD_COL_VARS}>
                <thead className="bg-card-elevated text-muted-foreground">
                  <tr>
                    <th scope="col" className="px-3 py-2.5 pr-3 font-medium">Subject / Title</th>
                    <th scope="col" className="px-3 py-2.5 pr-3 font-medium">Kind</th>
                    <th scope="col" className="px-3 py-2.5 pr-3 font-medium">Renderer</th>
                    <th scope="col" className="px-3 py-2.5 pr-3 font-medium">Cutoff</th>
                    <th scope="col" className="px-3 py-2.5 text-right font-medium">Actions</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border/60 text-gray-200">
                  {cards.map((card) => (
                    <tr key={`${card.card_kind}:${card.subject_key}:${card.convention}:${card.card_id}`}>
                      <th scope="row" className="px-3 py-2.5 pr-3 text-left font-normal">
                        <div className="font-medium text-white">{card.subject_label}</div>
                        <div className="text-[11px] font-normal text-muted-foreground">{card.title}</div>
                      </th>
                      <td className="px-3 py-2.5 pr-3 font-mono">{card.card_kind}</td>
                      <td className="px-3 py-2.5 pr-3">
                        <span
                          className={`inline-block rounded-full px-2 py-0.5 text-[11px] ${
                            card.render_mode === "model_glm"
                              ? "bg-emerald-500/15 text-emerald-300"
                              : "bg-amber-500/15 text-amber-300"
                          }`}
                        >
                          {card.render_mode}
                        </span>
                      </td>
                      <td className="px-3 py-2.5 pr-3 font-mono text-muted-foreground">{card.cutoff_at.slice(0, 10)}</td>
                      <td className="px-3 py-2.5 text-right">
                        <div className="inline-flex justify-end gap-1.5">
                          <button
                            type="button"
                            onClick={() => handleCardAction(card, "preview")}
                            disabled={busyId !== null}
                            className="rounded-lg border border-border bg-card px-2.5 py-1 text-[11px] font-medium text-gray-200 hover:border-accent disabled:opacity-50"
                          >
                            {busyId === `${card.card_id}:preview` ? "Loading…" : "Preview"}
                          </button>
                          <button
                            type="button"
                            onClick={() => handleCardAction(card, "html")}
                            disabled={busyId !== null}
                            className="rounded-lg border border-border bg-card px-2.5 py-1 text-[11px] font-medium text-gray-200 hover:border-accent disabled:opacity-50"
                          >
                            HTML
                          </button>
                          <button
                            type="button"
                            onClick={() => handleCardAction(card, "png")}
                            disabled={busyId !== null}
                            className="rounded-lg border border-accent/45 bg-accent/15 px-2.5 py-1 text-[11px] font-semibold text-accent-hover hover:border-accent disabled:opacity-50"
                          >
                            {busyId === `${card.card_id}:png` ? "Rendering…" : "PNG"}
                          </button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </>
      )}
    </div>
  );
}
