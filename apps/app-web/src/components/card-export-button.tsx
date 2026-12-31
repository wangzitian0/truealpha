"use client";

import { useState } from "react";
import { api, ApiError } from "@/client/api";
import { renderCardHtmlToPngBlob, triggerBlobDownload } from "@/client/card-png";
import type { PegGrowthConvention } from "@/client/strategy";
import { IconDownload, IconImage } from "@/components/icons";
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
  const [downloading, setDownloading] = useState(false);
  const [pngBusy, setPngBusy] = useState(false);
  const [queueBusy, setQueueBusy] = useState(false);
  const [notMaterialized, setNotMaterialized] = useState(false);
  const [noticeMessage, setNoticeMessage] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const effectiveKind = kind ?? (issuerId ? "entity" : "ranking");
  const cardKind = effectiveKind === "entity" ? "company" : effectiveKind === "etf" ? "etf" : "ranking";
  const fileBase = issuerId ? `truealpha-card-${cardKind}-${issuerId.replace(/[:]/g, "-")}` : `truealpha-card-${cardKind}`;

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
        return;
      }
      const content =
        targetFormat === "json"
          ? JSON.stringify(res.card, null, 2)
          : (res.rendered_html ?? "");
      const mime = targetFormat === "json" ? "application/json;charset=utf-8" : "text/html;charset=utf-8";
      const ext = targetFormat === "json" ? "json" : "html";
      triggerBlobDownload(new Blob([content], { type: mime }), `${fileBase}.${ext}`);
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
    <div className="flex w-full flex-col items-stretch gap-1.5 sm:inline-flex sm:w-auto sm:items-end">
      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          onClick={() => runExport(format, false)}
          disabled={busy}
          data-testid="card-export-button"
          data-export-kind={effectiveKind}
          data-export-format={format}
          data-export-convention={convention}
          data-export-universe={universe}
          className="inline-flex min-h-[40px] flex-1 items-center justify-center gap-1.5 rounded-xl border border-accent/45 bg-accent/15 px-3.5 py-2 text-xs font-semibold text-accent-hover transition hover:border-accent hover:bg-accent/25 active:opacity-80 disabled:opacity-50 sm:min-h-0 sm:flex-none"
          title="Export 1080x1440 3:4 portrait HTML card for Xiaohongshu"
        >
          <IconDownload className="h-3.5 w-3.5 shrink-0" />
          <span className="truncate">{downloading ? "Exporting..." : effectiveKindLabel(kind, issuerId)}</span>
        </button>
        {format === "html" && (
          <button
            type="button"
            onClick={() => runExport("html", true)}
            disabled={busy}
            data-testid="card-export-png-button"
            className="inline-flex min-h-[40px] items-center justify-center gap-1.5 rounded-xl border border-border bg-card-elevated px-3 py-2 text-xs font-semibold text-gray-200 transition hover:border-accent hover:text-white active:opacity-80 disabled:opacity-50 sm:min-h-0"
            title="Download 1080x1440 PNG image"
          >
            <IconImage className="h-3.5 w-3.5 shrink-0" />
            <span>{pngBusy ? "Rendering PNG..." : "Download PNG (1080×1440)"}</span>
          </button>
        )}
      </div>
      {notMaterialized && (
        <div className="flex flex-wrap items-center gap-2 sm:justify-end">
          <button
            type="button"
            onClick={() => runExport("json", false)}
            disabled={busy}
            data-testid="card-export-json-fallback"
            className="rounded-xl border border-border bg-card px-3 py-1.5 text-xs text-gray-200 hover:border-accent active:opacity-80"
          >
            Download JSON Verdict
          </button>
          {isAdmin && (
            <button
              type="button"
              onClick={queueMaterialization}
              disabled={busy}
              data-testid="card-materialize-button"
              className="rounded-xl border border-sky-700 bg-sky-950/60 px-3 py-1.5 text-xs text-sky-300 hover:border-sky-400 active:opacity-80"
            >
              {queueBusy ? "Queuing..." : "Queue HTML Materialization"}
            </button>
          )}
        </div>
      )}
      {noticeMessage && <span className="max-w-xs text-left text-[11px] text-emerald-300 sm:text-right">{noticeMessage}</span>}
      {errorMessage && (
        <span role="alert" className="max-w-xs text-left text-[11px] text-amber-300 sm:text-right">
          {errorMessage}
        </span>
      )}
    </div>
  );
}
