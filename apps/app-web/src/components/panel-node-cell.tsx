import { formatCell, formatRatio } from "@/client/format";
import type { WidePanelCell } from "@/client/api";
import { AvailabilityBadge } from "@/components/read-state";
import { confidenceBand, type ConfidenceBand } from "@/contracts/confidenceBands.generated";

const CONF_TONE: Record<ConfidenceBand, string> = {
  high: "text-emerald-400",
  medium: "text-amber-300",
  low: "text-red-400",
};

export function PanelNodeTd({
  node,
  formatted,
}: {
  node: WidePanelCell | null | undefined;
  formatted: string | null;
}) {
  const confNum = node?.confidence ? Number(node.confidence) : NaN;
  const band = confidenceBand(confNum);
  const avail = node?.availability;
  return (
    <td className="px-4 py-3 font-mono tabular-nums" title={node?.value ?? undefined}>
      <div>{formatCell(formatted)}</div>
      {node?.confidence && (
        <div className={`text-[11px] ${band ? CONF_TONE[band] : "text-gray-500"}`} title={node.confidence}>
          conf {formatCell(formatRatio(node.confidence))}
          {band ? ` · ${band}` : ""}
        </div>
      )}
      {avail && avail !== "available" && (
        <div className="mt-1">
          <AvailabilityBadge status={avail} />
        </div>
      )}
    </td>
  );
}
