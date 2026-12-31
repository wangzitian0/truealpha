"use client";

import { useEffect, useState } from "react";
import { api, ApiError } from "@/client/api";
import { renderCardHtmlToPngBlob, triggerBlobDownload } from "@/client/card-png";
import type { PegGrowthConvention } from "@/client/strategy";
import { IconDownload, IconImage, IconShare, IconX } from "@/components/icons";
import { universesWithRole } from "@/contracts/universes";

interface CardExportButtonProps {
  cutoff?: string;
  issuerId?: string;
  kind?: "ranking" | "entity" | "etf";
  format?: "html" | "json";
  convention?: PegGrowthConvention;
  universe?: string;
  isAdmin?: boolean;
}

function effectiveKindLabel(kind?: "ranking" | "entity" | "etf", issuerId?: string): string {
  if (kind === "etf") return "Export ETF HTML Card (1080×1440)";
  return issuerId ? "Export Entity 360 HTML Card (1080×1440)" : "Export Xiaohongshu HTML Card (1080×1440)";
}

export function CardExportButton({
  cutoff,
  issuerId,
  kind,
  format = "html",
  convention = "historical_cagr",
  universe = universesWithRole("strategy")[0] ?? "all",
  isAdmin = false,
}: CardExportButtonProps) {
  const [sheetOpen, setSheetOpen] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [pngBusy, setPngBusy] = useState(false);
  const [queueBusy, setQueueBusy] = useState(false);
  const [notMaterialized, setNotMaterialized] = useState(false);
  const [noticeMessage, setNoticeMessage] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const effectiveKind = kind ?? (issuerId ? "entity" : "ranking");
  const cardKind = effectiveKind === "entity" ? "company" : effectiveKind === "etf" ? "etf" : "ranking";
  const fileBase = issuerId ? `truealpha-card-${cardKind}-${issuerId.replace(/[:]/g, "-")}` : `truealpha-card-${cardKind}`;

  useEffect(() => {
    if (!sheetOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setSheetOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [sheetOpen]);

  async function runExport(targetFormat: "html" | "json", asPng: boolean = false) {
    if (asPng) setPngBusy(true);
    else setDownloading(true);
    setErrorMessage(null);
    setNoticeMessage(null);
    setNotMaterialized(false);
    try {
      const res = await api.exportCard({
        card_kind: cardKind,
        cutoff: cutoff ?? null,
        issuer_id: issuerId ?? null,
        convention,
        preset: null,
        universe: effectiveKind === "ranking" ? universe : null,
        format: targetFormat,
        persist: targetFormat === "html",
      });
      if (asPng) {
        if (!res.rendered_html) {
          throw new Error("No verified HTML returned for PNG export.");
        }
        const pngBlob = await renderCardHtmlToPngBlob(res.rendered_html);
        triggerBlobDownload(pngBlob, `${fileBase}.png`);
        setNoticeMessage("PNG downloaded.");
        return;
      }
      const content =
        targetFormat === "json"
          ? JSON.stringify(res.card, null, 2)
          : (res.rendered_html ?? "");
      const mime = targetFormat === "json" ? "application/json;charset=utf-8" : "text/html;charset=utf-8";
      const ext = targetFormat === "json" ? "json" : "html";
      triggerBlobDownload(new Blob([content], { type: mime }), `${fileBase}.${ext}`);
      setNoticeMessage(`${ext.toUpperCase()} downloaded.`);
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        setNotMaterialized(true);
      }
      setErrorMessage(err instanceof Error ? err.message : "Card export failed");
    } finally {
      setTimeout(() => {
        setDownloading(false);
        setPngBusy(false);
      }, 300);
    }
  }

  async function queueMaterialization() {
    setQueueBusy(true);
    setErrorMessage(null);
    setNoticeMessage(null);
    try {
      const subjectKey = issuerId?.trim() || "theme:large_model_value";
      const res = await api.triggerPipeline({
        kind: "card_materialization",
        card_kind: cardKind,
        subject_key: subjectKey,
        convention,
        universe: effectiveKind === "ranking" ? universe : "all",
        force_fetch: false,
      });
      setNotMaterialized(false);
      setNoticeMessage(`Queued materialization request #${res.request_id} (${res.run_key}).`);
    } catch (err) {
      setErrorMessage(err instanceof ApiError ? err.detail : err instanceof Error ? err.message : "Materialization request failed");
    } finally {
      setQueueBusy(false);
    }
  }

  const busy = downloading || pngBusy || queueBusy;

  return (
    <>
      <button
        type="button"
        onClick={() => setSheetOpen(true)}
        aria-haspopup="dialog"
        aria-expanded={sheetOpen}
        data-testid="card-export-sheet-trigger"
        className="inline-flex min-h-[36px] shrink-0 items-center gap-1.5 rounded-full border border-border bg-card-elevated/90 px-3 py-1.5 text-xs font-semibold text-gray-200 transition hover:border-accent hover:text-white active:opacity-80 sm:min-h-0"
        title="Export 1080×1440 research card"
      >
        <IconShare className="h-3.5 w-3.5 text-accent-hover" />
        <span>Export</span>
      </button>

      {sheetOpen && (
        <div
          className="fixed inset-0 z-50 flex items-end justify-center sm:items-center sm:p-4"
          role="dialog"
          aria-modal="true"
          aria-label="Export research card"
        >
          <button
            type="button"
            aria-label="Close export sheet"
            onClick={() => setSheetOpen(false)}
            className="fixed inset-0 bg-black/65 backdrop-blur-[2px]"
          />
          <div className="ios-sheet-enter relative z-10 w-full max-w-sm rounded-t-3xl border border-border bg-[#151a2b]/98 p-5 pb-[max(1.25rem,env(safe-area-inset-bottom,0px))] shadow-2xl shadow-black/80 sm:rounded-2xl sm:pb-5">
            <div className="mx-auto mb-3 h-1 w-10 rounded-full bg-border sm:hidden" aria-hidden="true" />
            <div className="mb-4 flex items-start justify-between gap-2">
              <div>
                <h2 className="text-base font-semibold text-white">Export Card</h2>
                <p className="text-xs text-muted-foreground">1080×1440 portrait share format (Xiaohongshu).</p>
              </div>
              <button
                type="button"
                aria-label="Close"
                onClick={() => setSheetOpen(false)}
                className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-muted text-gray-300 hover:text-white"
              >
                <IconX className="h-4 w-4" />
              </button>
            </div>

            <div className="flex flex-col gap-2.5">
              <button
                type="button"
                onClick={() => runExport(format, false)}
                disabled={busy}
                data-testid="card-export-button"
                data-export-kind={effectiveKind}
                data-export-format={format}
                data-export-convention={convention}
                data-export-universe={universe}
                className="inline-flex min-h-[46px] w-full items-center justify-center gap-2 rounded-xl border border-accent/50 bg-accent/20 px-4 py-2.5 text-sm font-semibold text-white transition hover:bg-accent/30 active:opacity-85 disabled:opacity-50"
              >
                <IconDownload className="h-4 w-4 shrink-0 text-accent-hover" />
                <span className="truncate">{downloading ? "Exporting…" : effectiveKindLabel(kind, issuerId)}</span>
              </button>

              {format === "html" && (
                <button
                  type="button"
                  onClick={() => runExport("html", true)}
                  disabled={busy}
                  data-testid="card-export-png-button"
                  className="inline-flex min-h-[46px] w-full items-center justify-center gap-2 rounded-xl border border-border bg-card px-4 py-2.5 text-sm font-semibold text-gray-100 transition hover:border-accent hover:text-white active:opacity-85 disabled:opacity-50"
                >
                  <IconImage className="h-4 w-4 shrink-0 text-muted-foreground" />
                  <span>{pngBusy ? "Rendering PNG…" : "Download PNG (1080×1440)"}</span>
                </button>
              )}

              {notMaterialized && (
                <div className="mt-1 flex flex-col gap-2 border-t border-border/70 pt-3">
                  <button
                    type="button"
                    onClick={() => runExport("json", false)}
                    disabled={busy}
                    data-testid="card-export-json-fallback"
                    className="min-h-[42px] w-full rounded-xl border border-border bg-background/60 px-3 py-2 text-xs font-medium text-gray-200 hover:border-accent"
                  >
                    Download JSON Verdict
                  </button>
                  {isAdmin && (
                    <button
                      type="button"
                      onClick={queueMaterialization}
                      disabled={busy}
                      data-testid="card-materialize-button"
                      className="min-h-[42px] w-full rounded-xl border border-sky-700 bg-sky-950/60 px-3 py-2 text-xs font-medium text-sky-300 hover:border-sky-400"
                    >
                      {queueBusy ? "Queuing…" : "Queue HTML Materialization"}
                    </button>
                  )}
                </div>
              )}

              {noticeMessage && <p className="text-center text-xs text-emerald-300">{noticeMessage}</p>}
              {errorMessage && (
                <p role="alert" className="rounded-lg border border-amber-500/30 bg-amber-950/30 px-3 py-2 text-xs text-amber-200">
                  {errorMessage}
                </p>
              )}
            </div>
          </div>
        </div>
      )}
    </>
  );
}
