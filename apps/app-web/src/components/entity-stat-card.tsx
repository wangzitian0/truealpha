import type { ReactNode } from "react";

export function StatBox({
  label,
  value,
  title,
  testId,
  valueClass = "text-white",
}: {
  label: string;
  value: ReactNode;
  title?: string;
  testId?: string;
  valueClass?: string;
}) {
  const sizeClass = typeof value === "string" && value.length > 14 ? "text-sm leading-snug" : "text-lg sm:text-xl";
  return (
    <div className="min-w-0 rounded-2xl border border-border/80 bg-card/90 p-3.5 shadow-sm sm:p-4">
      <div className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">{label}</div>
      <div
        className={`mt-1.5 break-words [overflow-wrap:anywhere] font-mono font-bold ${sizeClass} ${valueClass}`}
        data-testid={testId}
        title={title}
      >
        {value}
      </div>
    </div>
  );
}
