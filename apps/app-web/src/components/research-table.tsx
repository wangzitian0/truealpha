import type { CSSProperties, ReactNode } from "react";
import { TableQuickFilter } from "@/components/table-quick-filter";

/** Shared research table wrapper, sticky desktop headers, mobile iOS card view, and optional quick filter (#1679). */
export function ResearchTable({
  caption,
  headers,
  children,
  className = "rounded-2xl border border-border/80 bg-card/60 overflow-hidden",
  tableClassName = "w-full text-left text-sm",
  theadClassName = "bg-card-elevated text-[11px] font-semibold uppercase tracking-wider text-muted-foreground",
  tableTestId,
  mobileCards = true,
  filterPlaceholder,
}: {
  caption?: string;
  headers: readonly string[];
  children: ReactNode;
  className?: string;
  tableClassName?: string;
  theadClassName?: string;
  tableTestId?: string;
  mobileCards?: boolean;
  filterPlaceholder?: string;
}) {
  const colVars: CSSProperties = {};
  const varRecord = colVars as Record<string, string>;
  headers.slice(0, 20).forEach((label, index) => {
    varRecord[`--th-${index + 1}`] = JSON.stringify(label);
  });

  return (
    <div
      className={`ta-table-shell ${className}`}
      data-mobile-view={mobileCards ? "cards" : "table"}
    >
      {(filterPlaceholder || mobileCards) && (
        <TableQuickFilter
          placeholder={filterPlaceholder}
          enableViewToggle={mobileCards}
          defaultMobileView={mobileCards ? "cards" : "table"}
        />
      )}
      <div
        className="ta-table-scroll"
        tabIndex={0}
        role="region"
        aria-label={caption || "Data table"}
      >
        <table className={tableClassName} data-testid={tableTestId} style={colVars}>
          {caption && <caption className="sr-only">{caption}</caption>}
          <thead className={theadClassName}>
            <tr>
              {headers.map((h) => (
                <th key={h} scope="col" className="px-4 py-3">
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>{children}</tbody>
        </table>
      </div>
    </div>
  );
}
