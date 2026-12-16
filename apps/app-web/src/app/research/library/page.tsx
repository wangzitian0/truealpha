import Link from "next/link";
import { api } from "@/client/api";
import { CreateDocumentForm, DeleteDocumentButton } from "@/components/document-actions";
import { LibraryCardsSection } from "@/components/library-cards-section";
import { LibraryReportPreviewCard } from "@/components/library-report-preview-card";
import { loadAuthed } from "../../_load";
import { ReadStateNotice } from "@/components/read-state";

export const dynamic = "force-dynamic";

const CARD_KINDS = ["", "ranking", "strategy_summary", "company", "etf"] as const;

export default async function LibraryPage({
  searchParams,
}: {
  searchParams: Promise<{ before_created_at?: string; before_document_id?: string; card_kind?: string; offset?: string }>;
}) {
  const sp = await searchParams;
  const cardKind = sp.card_kind || undefined;
  const cardOffset = Math.max(0, Number.parseInt(sp.offset ?? "0", 10) || 0);
  const cardLimit = 25;

  const [{ data: cardsData, error: cardsError }, { data, error }] = await Promise.all([
    loadAuthed("/research/library", (opts) =>
      api.listCards({ card_kind: cardKind, limit: cardLimit, offset: cardOffset }, opts),
    ),
    loadAuthed("/research/library", (opts) =>
      api.listDocuments({ before_created_at: sp.before_created_at, before_document_id: sp.before_document_id }, opts),
    ),
  ]);
  const cards = cardsData?.cards ?? [];
  const totalCards = cardsData?.total ?? 0;
  const docs = data?.documents ?? [];

  return (
    <section aria-labelledby="library-heading" className="space-y-6">
      <div>
        <h1 id="library-heading" className="text-2xl font-bold tracking-tight">Research Library</h1>
        <p className="mt-1 text-sm text-gray-400">
          Governed Xiaohongshu HTML cards via <code className="text-accent">/api/v1/library/cards</code> and owner-isolated notes via <code className="text-accent">/api/v1/library/documents</code>.
        </p>
      </div>

      <div className="space-y-3">
        <div className="flex flex-wrap items-center gap-2 text-xs">
          {CARD_KINDS.map((kind) => {
            const active = (sp.card_kind ?? "") === kind;
            const href = kind ? `/research/library?card_kind=${encodeURIComponent(kind)}` : "/research/library";
            return (
              <Link
                key={kind || "all"}
                href={href}
                className={`rounded-lg border px-2.5 py-1 ${
                  active ? "border-accent bg-accent/15 text-accent" : "border-border text-gray-300 hover:border-accent"
                }`}
              >
                {kind || "All cards"}
              </Link>
            );
          })}
        </div>
        {cardsError && <ReadStateNotice state={{ kind: "error", message: cardsError }} />}
        <LibraryCardsSection cards={cards} total={totalCards} />
        {(cardOffset > 0 || cardOffset + cards.length < totalCards) && (
          <div className="flex items-center justify-between gap-3 text-xs">
            {cardOffset > 0 ? (
              <Link
                href={`/research/library?${new URLSearchParams({
                  ...(cardKind ? { card_kind: cardKind } : {}),
                  offset: String(Math.max(0, cardOffset - cardLimit)),
                }).toString()}`}
                className="rounded-lg border border-border px-3 py-1.5 text-gray-300 hover:border-accent"
              >
                ← Previous cards
              </Link>
            ) : (
              <span />
            )}
            {cardOffset + cards.length < totalCards && (
              <Link
                href={`/research/library?${new URLSearchParams({
                  ...(cardKind ? { card_kind: cardKind } : {}),
                  offset: String(cardOffset + cardLimit),
                }).toString()}`}
                className="rounded-lg border border-border px-3 py-1.5 text-accent hover:border-accent"
              >
                Next cards →
              </Link>
            )}
          </div>
        )}
      </div>

      <LibraryReportPreviewCard />

      <div className="space-y-4">
        <h2 className="text-lg font-semibold text-white">Saved Notes</h2>
        <CreateDocumentForm />
        {error && <ReadStateNotice state={{ kind: "error", message: error }} />}
        {docs.length === 0 && !error ? (
          <ReadStateNotice state={{ kind: "empty" }} overrides={{ empty: "No documents saved yet." }} />
        ) : (
          <ul className="divide-y divide-border rounded-xl border border-border bg-card">
            {docs.map((doc) => (
              <li key={doc.document_id} className="flex items-center justify-between px-4 py-3 text-sm">
                <div>
                  <Link href={`/research/library/${encodeURIComponent(doc.document_id)}`} className="inline-flex items-center gap-2 text-accent hover:underline">
                    <span>Saved Note</span>
                    <code data-evidence="true" className="font-mono text-xs text-gray-400">{doc.document_id}</code>
                  </Link>
                  <div className="text-xs text-gray-500">Created {doc.created_at}</div>
                </div>
                <DeleteDocumentButton documentId={doc.document_id} />
              </li>
            ))}
          </ul>
        )}
      </div>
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
