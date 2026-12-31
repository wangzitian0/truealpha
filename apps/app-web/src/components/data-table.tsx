import type { ReactNode } from "react";

/** A table with one header row of plain labels; the caller renders the body rows. */
export function DataTable({
  headers,
  children,
  className = "w-full text-left text-sm",
}: {
  headers: readonly string[];
  children: ReactNode;
  className?: string;
}) {
  return (
    <table className={className}>
      <thead>
        <tr className="text-xs font-medium uppercase tracking-wider text-muted-foreground">
          {headers.map((h, i) => (
            <th key={h} scope="col" className={i < headers.length - 1 ? "whitespace-nowrap pb-2 pr-4 font-medium" : "whitespace-nowrap pb-2 font-medium"}>
              {h}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>{children}</tbody>
    </table>
  );
}

/** The bordered card paragraph that a section shows when it has no rows. */
export function EmptyNotice({ children }: { children: ReactNode }) {
  return <p className="rounded-2xl border border-border bg-card p-4 text-sm text-muted-foreground">{children}</p>;
}
