"use client";

import { useState } from "react";
import { renderCardHtmlToPngBlob, triggerBlobDownload } from "@/client/card-png";

export function DocumentCardActions({
  documentId,
  htmlContent,
}: {
  documentId: string;
  htmlContent: string;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const baseName = documentId.replace(/[:]/g, "-");

  async function downloadPng() {
    setBusy(true);
    setError(null);
    try {
      const blob = await renderCardHtmlToPngBlob(htmlContent);
      triggerBlobDownload(blob, `${baseName}.png`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to render PNG.");
    } finally {
      setBusy(false);
    }
  }

  function downloadHtml() {
    triggerBlobDownload(new Blob([htmlContent], { type: "text/html;charset=utf-8" }), `${baseName}.html`);
  }

  return (
    <div className="flex flex-col items-end gap-1">
      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          onClick={downloadPng}
          disabled={busy}
          data-testid="doc-download-png"
          className="rounded-lg border border-accent/40 bg-accent/10 px-3 py-1.5 text-xs font-semibold text-accent hover:border-accent hover:bg-accent/20 disabled:opacity-50"
        >
          {busy ? "Rendering PNG..." : "Download PNG (1080×1440)"}
        </button>
        <button
          type="button"
          onClick={downloadHtml}
          disabled={busy}
          data-testid="doc-download-html"
          className="rounded-lg border border-border px-3 py-1.5 text-xs text-gray-200 hover:border-accent disabled:opacity-50"
        >
          Download HTML
        </button>
      </div>
      {error && <p className="text-xs text-amber-300">{error}</p>}
    </div>
  );
}
