"use client";

import { useState, type FormEvent } from "react";
import { useRouter } from "next/navigation";
import { api, ApiError } from "@/client/api";

export function CreateDocumentForm() {
  const router = useRouter();
  const [sourceId, setSourceId] = useState("");
  const [content, setContent] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.createDocument({ source_artifact_id: sourceId, content, content_type: "text/plain; charset=utf-8" });
      setSourceId("");
      setContent("");
      router.refresh();
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : "Failed to save note");
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={submit} className="space-y-3 rounded-2xl border border-border/80 bg-card/90 p-4 sm:p-5">
      <div className="flex flex-col gap-2.5 sm:flex-row">
        <input
          value={sourceId}
          onChange={(e) => setSourceId(e.target.value)}
          placeholder="Artifact ID (e.g. note:nvda-2026q3)"
          required
          className="min-h-[44px] flex-1 rounded-xl border border-border bg-background/80 px-3.5 py-2 text-base text-white placeholder:text-muted-foreground focus:border-accent sm:min-h-0 sm:text-sm"
        />
        <button type="submit" disabled={busy} className="min-h-[44px] rounded-xl bg-accent px-4 py-2 text-sm font-semibold text-white transition hover:bg-accent-hover active:opacity-85 disabled:opacity-50 sm:min-h-0">
          {busy ? "Saving..." : "Save note"}
        </button>
      </div>
      <textarea
        value={content}
        onChange={(e) => setContent(e.target.value)}
        placeholder="Research note or markdown..."
        rows={3}
        required
        className="w-full rounded-xl border border-border bg-background/80 px-3.5 py-2.5 text-base text-white placeholder:text-muted-foreground focus:border-accent sm:text-sm"
      />
      {error && <p className="text-xs text-rose-400">{error}</p>}
    </form>
  );
}

export function DeleteDocumentButton({ documentId }: { documentId: string }) {
  const router = useRouter();
  const [busy, setBusy] = useState(false);
  return (
    <button
      type="button"
      disabled={busy}
      onClick={async () => {
        setBusy(true);
        try {
          await api.deleteDocument(documentId);
          router.refresh();
        } finally {
          setBusy(false);
        }
      }}
      className="rounded-xl border border-rose-500/40 px-3 py-1.5 text-xs font-medium text-rose-300 transition hover:bg-rose-500/10 active:opacity-80 disabled:opacity-50"
    >
      Delete
    </button>
  );
}
