import Link from "next/link";
import { api } from "@/client/api";
import { decodeRouteParam } from "@/client/format";
import { DocumentCardActions } from "@/components/document-card-actions";
import { ReadStateNotice } from "@/components/read-state";
import { loadAuthed } from "../../../_load";

export const dynamic = "force-dynamic";

export default async function DocumentDetailPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const { data: detail, error } = await loadAuthed("/research/library", (opts) => api.getDocument(decodeRouteParam(id), opts), { notFoundOn404: true });
  if (!detail) return error ? <ReadStateNotice state={{ kind: "error", message: error }} /> : <p className="text-sm text-rose-400">Document unavailable.</p>;
  const revs = detail.revisions ?? [];
  const isHtml = revs[revs.length - 1]?.artifact_content_type.toLowerCase().includes("text/html") ?? false;

  return (
    <section aria-labelledby="doc-detail-heading" className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <Link href="/research/library" className="text-xs text-accent hover:underline">← Back to library</Link>
          <div className="mt-1 flex flex-wrap items-center gap-3">
            <h1 id="doc-detail-heading" className="text-xl font-bold text-white">Saved Note</h1>
            <span data-evidence="true" className="rounded border border-border bg-card px-2 py-0.5 font-mono text-xs text-gray-400">{detail.document.document_id}</span>
          </div>
          <p className="text-xs text-gray-500">Created {detail.document.created_at} · {revs.length} revision(s)</p>
        </div>
        {isHtml && detail.latest_content && (
          <DocumentCardActions documentId={detail.document.document_id} htmlContent={detail.latest_content} />
        )}
      </div>
      {detail.latest_content != null && (isHtml ? (
        <iframe sandbox="" srcDoc={detail.latest_content} title="Research Card HTML Preview" className="h-[720px] w-full rounded-xl border border-border bg-white" />
      ) : (
        <pre className="overflow-x-auto whitespace-pre-wrap rounded-xl border border-border bg-card p-4 font-mono text-xs text-gray-200">{detail.latest_content}</pre>
      ))}
      <div className="rounded-xl border border-border bg-card p-4">
        <h2 className="mb-2 text-sm font-semibold">Revisions</h2>
        <ul className="space-y-2 font-mono text-xs text-gray-400">
          {revs.map((rev) => (
            <li key={rev.revision_id}><span data-evidence="true">{rev.revision_id}</span> · <span data-evidence="true">{rev.source_artifact_id}</span> · {rev.artifact_content_type} · {rev.artifact_byte_length} bytes</li>
          ))}
        </ul>
      </div>
    </section>
  );
}
