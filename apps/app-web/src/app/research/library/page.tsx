import Link from "next/link";
import { api } from "@/client/api";
import { CreateDocumentForm, DeleteDocumentButton } from "@/components/document-actions";
import { LibraryReportPreviewCard } from "@/components/library-report-preview-card";
import { loadAuthed } from "../../_load";
import { ReadStateNotice } from "@/components/read-state";

export const dynamic = "force-dynamic";

export default async function LibraryPage({ searchParams }: { searchParams: Promise<{ before_created_at?: string; before_document_id?: string }> }) {
  const sp = await searchParams;
  const { data, error } = await loadAuthed("/research/library", (opts) =>
    api.listDocuments({ before_created_at: sp.before_created_at, before_document_id: sp.before_document_id }, opts),
  );
  const docs = data?.documents ?? [];

  return (
    <section aria-labelledby="library-heading" className="space-y-6">
      <div>
        <h1 id="library-heading" className="text-2xl font-bold tracking-tight">Research Library</h1>
        <p className="mt-1 text-sm text-gray-400">Owner-isolated notes &amp; archived Xiaohongshu HTML cards via <code className="text-accent">/api/v1/library/documents</code>.</p>
      </div>
      <CreateDocumentForm />
      <LibraryReportPreviewCard />
      {error && <ReadStateNotice state={{ kind: "error", message: error }} />}
      {docs.length === 0 && !error ? (
        <ReadStateNotice state={{ kind: "empty" }} overrides={{ empty: "No documents saved yet." }} />
      ) : (
        <ul className="divide-y divide-border rounded-xl border border-border bg-card">
          {docs.map((doc) => (
            <li key={doc.document_id} className="flex items-center justify-between px-4 py-3 text-sm">
              <div>
                <Link href={`/research/library/${encodeURIComponent(doc.document_id)}`} className="font-mono text-accent hover:underline">{doc.document_id}</Link>
                <div className="text-xs text-gray-500">Created {doc.created_at}</div>
              </div>
              <DeleteDocumentButton documentId={doc.document_id} />
            </li>
          ))}
        </ul>
      )}
      {(sp.before_created_at || data?.next_before) && (
        <div className="flex items-center justify-between gap-3 text-xs">
          {sp.before_created_at ? (
            <Link href="/research/library" className="rounded-lg border border-border px-3 py-1.5 text-gray-300 hover:border-accent hover:text-white">
              ← Latest
            </Link>
          ) : (
            <span />
          )}
          {data?.next_before && (
            <Link
              href={`/research/library?before_created_at=${encodeURIComponent(data.next_before.created_at)}&before_document_id=${encodeURIComponent(data.next_before.document_id)}`}
              className="rounded-lg border border-border px-3 py-1.5 text-accent hover:border-accent"
            >
              Older documents →
            </Link>
          )}
        </div>
      )}
    </section>
  );
}
