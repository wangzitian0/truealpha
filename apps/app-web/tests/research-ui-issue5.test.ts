import { renderToStaticMarkup } from "react-dom/server";
import { formatNumberMagnitude } from "../src/client/format";
import { StatBox } from "../src/components/entity-stat-card";
import { TraceInputsTable } from "../src/components/trace-inputs-table";

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}

assert(formatNumberMagnitude("42.126789") === "42.13", "formatNumberMagnitude rounds sub-1000 float");
assert(formatNumberMagnitude("350") === "350", "formatNumberMagnitude preserves integer");
assert(formatNumberMagnitude("0") === "0", "formatNumberMagnitude preserves zero");
assert(formatNumberMagnitude("1500") === "1,500", "formatNumberMagnitude formats thousands");
assert(formatNumberMagnitude("2500000") === "2.50M", "formatNumberMagnitude formats millions");

const nodesHtml = renderToStaticMarkup(
  TraceInputsTable({
    mode: "nodes",
    nodeValues: [
      {
        node_key: "gross_profit",
        value: "123.4567",
        unit: "USD",
        period: "2026-09-30",
        confidence: "0.91",
        availability_status: "available",
        reason_codes: [],
      } as never,
    ],
  }),
);
assert(!nodesHtml.includes("Core result:"), "nodes mode must hide Core result header");
assert(nodesHtml.includes("Confidence"), "nodes mode must label Confidence column");
assert(nodesHtml.includes("123.46 USD"), "nodes mode must round sub-1000 values");

const lineageHtml = renderToStaticMarkup(
  TraceInputsTable({
    mode: "lineage",
    nodeValues: [],
    lineageResultId: "res-123",
    lineageInputs: [{ key: "revenue", value: "12.3456 USD", period: "2026-09-30", knowable_at: "2026-10-15T00:00:00Z" }],
  }),
);
assert(lineageHtml.includes("Core result: res-123."), "lineage mode must show Core result header");
assert(lineageHtml.includes("Knowable at"), "lineage mode must label Knowable at");
assert(lineageHtml.includes("12.35 USD"), "lineage mode must round sub-1000 lineage values");

const statHtml = renderToStaticMarkup(
  StatBox({
    label: "PEG",
    value: "insufficient_earnings_history",
  }),
);
assert(statHtml.includes("break-words") && statHtml.includes("text-sm"), "StatBox must wrap long values cleanly");

console.log("research-ui-issue5: verified formatNumberMagnitude, TraceInputsTable modes, and StatBox wrapping");
