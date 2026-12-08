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
  const sizeClass = typeof value === "string" && value.length > 14 ? "text-sm leading-snug" : "text-xl";
  return (
    <div className="min-w-0 rounded-lg border border-border/60 bg-slate-900/50 p-3">
      <div className="text-xs text-gray-400">{label}</div>
      <div
        className={`mt-1 break-words [overflow-wrap:anywhere] font-mono font-bold ${sizeClass} ${valueClass}`}
        data-testid={testId}
        title={title}
      >
        {value}
      </div>
    </div>
  );
}
