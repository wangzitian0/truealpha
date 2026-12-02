"use client";

import { useState } from "react";
import { api, ApiError } from "@/client/api";
import { triggerBlobDownload } from "@/client/card-png";

export function LibraryReportPreviewCard() {
  const [status, setStatus] = useState<string | null>(null);
  const [reportId, setReportId] = useState<string | null>(null);
  const [markdown, setMarkdown] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function previewThemeReport() {
    setBusy(true);
    setStatus(null);
    try {
      const report = await api.getLibraryReport({
        report_kind: "theme_ranking",
        target_entity_ids: "theme:large_model_value",
        format: "markdown",
      });
      setReportId(report.report_id);
      setMarkdown(report.markdown ?? "");
      setStatus(`${report.report_id} (${report.schema_version})`);
    } catch (err) {
      setStatus(err instanceof ApiError ? err.detail : err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  function downloadMarkdown() {
    if (!markdown) return;
    const base = (reportId ?? "truealpha-theme-report").replace(/[:]/g, "-");
    triggerBlobDownload(new Blob([markdown], { type: "text/markdown;charset=utf-8" }), `${base}.md`);
  }

  async function saveToLibrary() {
    if (!markdown || !reportId) return;
    setBusy(true);
    try {
      const saved = await api.createDocument({
        source_artifact_id: reportId,
        content_type: "text/markdown; charset=utf-8",
        content: markdown,
      });
      setStatus(`Saved ${saved.document.document_id} from ${reportId}.`);
    } catch (err) {
      setStatus(err instanceof ApiError ? err.detail : err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-3 rounded-xl border border-border bg-card p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-sm font-semibold text-white">Library Report Preview</h2>
          <p className="text-xs text-gray-400">
            Generate a deterministic theme report via <code className="text-accent">GET /api/v1/library/reports</code>.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={previewThemeReport}
            disabled={busy}
            data-testid="library-report-preview-button"
            className="rounded-lg border border-border px-3 py-1.5 text-xs text-gray-200 hover:border-accent disabled:opacity-50"
          >
            {busy ? "Loading…" : "Preview theme report"}
          </button>
          {markdown && (
            <>
              <button
                type="button"
                onClick={downloadMarkdown}
                disabled={busy}
                data-testid="library-report-download-md"
                className="rounded-lg border border-border px-3 py-1.5 text-xs text-gray-200 hover:border-accent disabled:opacity-50"
              >
                Download .md
              </button>
              <button
                type="button"
                onClick={saveToLibrary}
                disabled={busy}
                data-testid="library-report-save"
                className="rounded-lg border border-accent/40 bg-accent/10 px-3 py-1.5 text-xs font-semibold text-accent hover:border-accent disabled:opacity-50"
              >
                Save to Library
              </button>
            </>
          )}
        </div>
      </div>
      {status && <p className="font-mono text-xs text-gray-300">{status}</p>}
      {markdown && (
        <pre
          data-testid="library-report-markdown"
          className="max-h-96 overflow-auto whitespace-pre-wrap rounded-lg border border-border bg-black/40 p-3 font-mono text-xs text-gray-200"
        >
          {markdown}
        </pre>
      )}
    </div>
  );
}
