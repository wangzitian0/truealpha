import Link from "next/link";
import { api } from "@/client/api";
import { decodeRouteParam } from "@/client/format";
import { DocumentCardActions } from "@/components/document-card-actions";
import { IconArrowLeft } from "@/components/icons";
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
      <div className="flex flex-col gap-4 sm:flex-row sm:flex-wrap sm:items-start sm:justify-between">
        <div className="min-w-0 space-y-2">
          <Link href="/research/library" className="inline-flex items-center gap-1.5 rounded-full border border-border bg-card px-3 py-1.5 text-xs font-medium text-gray-300 hover:border-accent hover:text-white">
            <IconArrowLeft className="h-3.5 w-3.5" />
            <span>Back to library</span>
          </Link>
          <div className="flex flex-wrap items-center gap-2.5">
            <h1 id="doc-detail-heading" className="text-xl font-bold text-white sm:text-2xl">Saved Note</h1>
            <span data-evidence="true" className="rounded-full border border-border bg-card px-2.5 py-0.5 font-mono text-xs text-muted-foreground">{detail.document.document_id}</span>
          </div>
          <p className="text-xs text-muted-foreground">Created {detail.document.created_at} · {revs.length} revision(s)</p>
        </div>
        {isHtml && detail.latest_content && (
          <DocumentCardActions documentId={detail.document.document_id} htmlContent={detail.latest_content} />
        )}
      </div>
      {detail.latest_content != null && (isHtml ? (
        <iframe sandbox="" srcDoc={detail.latest_content} title="Research Card HTML Preview" className="h-[min(720px,75dvh)] w-full rounded-2xl border border-border bg-white" />
      ) : (
        <pre className="overflow-x-auto whitespace-pre-wrap rounded-2xl border border-border/80 bg-card/90 p-4 font-mono text-xs text-gray-200 sm:p-5">{detail.latest_content}</pre>
      ))}
      <div className="rounded-2xl border border-border/80 bg-card/90 p-4 sm:p-5">
        <h2 className="mb-2 text-sm font-semibold text-white">Revisions</h2>
        <ul className="space-y-2 font-mono text-xs text-muted-foreground">
          {revs.map((rev) => (
            <li key={rev.revision_id} className="break-all"><span data-evidence="true">{rev.revision_id}</span> · <span data-evidence="true">{rev.source_artifact_id}</span> · {rev.artifact_content_type} · {rev.artifact_byte_length} bytes</li>
          ))}
        </ul>
      </div>
    </section>
  );
}
