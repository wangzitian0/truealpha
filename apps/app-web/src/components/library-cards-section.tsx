"use client";

import { useState } from "react";
import { api, ApiError, type ResearchCardSummary } from "@/client/api";
import { renderCardHtmlToPngBlob, triggerBlobDownload } from "@/client/card-png";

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
    <div className="space-y-4 rounded-xl border border-border bg-card p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-sm font-semibold text-white">Governed Xiaohongshu Cards ({total})</h2>
          <p className="text-xs text-gray-400">
            Materialized 1080×1440 visual cards served via <code className="text-accent">/api/v1/library/cards</code>.
          </p>
        </div>
      </div>
      {error && <p className="rounded-lg border border-red-500/30 bg-red-950/30 px-3 py-2 text-xs text-red-200">{error}</p>}
      {previewHtml && (
        <div className="space-y-2 rounded-lg border border-border bg-black/50 p-3">
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs font-medium text-gray-200">Preview: {previewTitle}</span>
            <button
              type="button"
              onClick={() => {
                setPreviewHtml(null);
                setPreviewTitle(null);
              }}
              className="rounded border border-border px-2 py-0.5 text-xs text-gray-300 hover:border-accent"
            >
              Close
            </button>
          </div>
          <iframe
            title={previewTitle ?? "Research card preview"}
            srcDoc={previewHtml}
            sandbox=""
            className="h-[540px] w-full rounded border border-border bg-white"
          />
        </div>
      )}
      {cards.length === 0 ? (
        <p className="text-xs text-gray-400">No governed cards found for the current filter.</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-border text-gray-400">
              <tr>
                <th className="py-2 pr-3 font-medium">Subject / Title</th>
                <th className="py-2 pr-3 font-medium">Kind</th>
                <th className="py-2 pr-3 font-medium">Renderer</th>
                <th className="py-2 pr-3 font-medium">Cutoff</th>
                <th className="py-2 text-right font-medium">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border/60 text-gray-200">
              {cards.map((card) => (
                <tr key={`${card.card_kind}:${card.subject_key}:${card.convention}:${card.card_id}`}>
                  <td className="py-2.5 pr-3">
                    <div className="font-medium text-white">{card.subject_label}</div>
                    <div className="text-[11px] text-gray-400">{card.title}</div>
                  </td>
                  <td className="py-2.5 pr-3 font-mono">{card.card_kind}</td>
                  <td className="py-2.5 pr-3">
                    <span
                      className={`inline-block rounded px-1.5 py-0.5 text-[11px] ${
                        card.render_mode === "model_glm"
                          ? "bg-emerald-500/15 text-emerald-300"
                          : "bg-amber-500/15 text-amber-300"
                      }`}
                    >
                      {card.render_mode}
                    </span>
                  </td>
                  <td className="py-2.5 pr-3 font-mono text-gray-400">{card.cutoff_at.slice(0, 10)}</td>
                  <td className="py-2.5 text-right">
                    <div className="inline-flex flex-wrap justify-end gap-1.5">
                      <button
                        type="button"
                        onClick={() => handleCardAction(card, "preview")}
                        disabled={busyId !== null}
                        className="rounded border border-border px-2 py-1 text-[11px] text-gray-200 hover:border-accent disabled:opacity-50"
                      >
                        {busyId === `${card.card_id}:preview` ? "Loading…" : "Preview"}
                      </button>
                      <button
                        type="button"
                        onClick={() => handleCardAction(card, "html")}
                        disabled={busyId !== null}
                        className="rounded border border-border px-2 py-1 text-[11px] text-gray-200 hover:border-accent disabled:opacity-50"
                      >
                        HTML
                      </button>
                      <button
                        type="button"
                        onClick={() => handleCardAction(card, "png")}
                        disabled={busyId !== null}
                        className="rounded border border-accent/40 bg-accent/10 px-2 py-1 text-[11px] font-medium text-accent hover:border-accent disabled:opacity-50"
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
      )}
    </div>
  );
}
