import { renderToStaticMarkup } from "react-dom/server";
import { __setApiFetch } from "../src/client/api";
import { formatFactorValue } from "../src/components/factor-format";

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}

// Verify polymorphic value formatter across heterogeneous forest node types
assert(formatFactorValue("12345000000", "currency") === "$12.35B", "currency formatting");
assert(formatFactorValue("412500", "per_employee") === "$412.5K/emp", "per_employee formatting");
assert(formatFactorValue("18.456", "ratio") === "18.46", "ratio formatting");
assert(formatFactorValue("0.246", "percentage") === "24.6%", "percentage formatting");
assert(formatFactorValue("large_model_native", "enum", "tier") === "Large Model Native", "enum tier formatting");
assert(formatFactorValue("price_to_gross_profit", "text", "valuation_basis") === "P/GP", "text basis formatting");

const bunTestModuleId = "bun:test";
const { mock } = (await import(bunTestModuleId)) as {
  mock: { module: (id: string, factory: () => Record<string, unknown>) => void };
};

mock.module("@/server/auth/request-context", () => ({
  getServerPrincipal: async () => ({
    principalKind: "member",
    context: {
      contextId: "ctx:3d-test",
      principalId: "principal:member",
      tenantId: "tenant:truealpha",
      sessionId: "sess:3d-test",
      authenticationMethod: "session",
      issuedAt: "2026-12-31T00:00:00Z",
      expiresAt: "2026-12-31T12:00:00Z",
    },
    requestOpts: { headers: { Cookie: "ta_session=test" } },
  }),
}));

const { default: RankingsPage } = await import("../src/app/research/rankings/page");
const { default: EntityDetailPage } = await import("../src/app/research/entities/[id]/page");
const { default: TracePage } = await import("../src/app/research/trace/page");

const ISSUER_ID = "issuer:cik:0001045810";

const jsonRes = (body: unknown) =>
  new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });

__setApiFetch(async (input) => {
  const url = String(input);
  if (url.includes("/api/v1/auth/session")) {
    return jsonRes({
      authenticated: true,
      principal_id: "principal:test",
      tenant_id: "tenant:test",
      principal_kind: "member",
      email: "member@example.com",
    });
  }
  if (url.includes("/api/v1/strategy/rankings")) {
    return jsonRes({
      available: true,
      strategy_id: "large_model_value_v0",
      strategy_run_id: "strategy-run:1",
      governed: true,
      head_age_hours: 4.5,
      head_limit_hours: 72,
      head_freshness: "fresh",
      definition_version: "1.0.0",
      review_state: "reviewed",
      cutoff_at: "2026-12-30T00:00:00Z",
      universe: "sp500",
      convention: "historical_cagr",
      factor_key: "gppe_uniform_charge_v0",
      factor_label: "GPPE Uniform Charge (v0)",
      factor_value_kind: "per_employee",
      sort_dir: "desc",
      query: "",
      offset: 0,
      limit: 25,
      total: 500,
      rows: [
        {
          issuer_id: ISSUER_ID,
          label: "NVDA · NVIDIA Corp",
          cutoff_at: "2026-12-30T00:00:00Z",
          outcome: "selected",
          eligible: true,
          tier: "large_model_native",
          rank: 1,
          valuation_basis: "price_to_gross_profit",
          current_multiple: "22.4",
          target_multiple: "30.0",
          valuation_gap: "0.339",
          confidence: "0.91",
          availability: "available",
          source_evidence_status: "verified",
          peg_reason_codes: [],
          active_factor: {
            node_key: "gppe_uniform_charge_v0",
            period: "2026-01-31",
            value: "1850000",
            confidence: "0.91",
            availability: "available",
          },
          gppe_variants: {
            gppe_uniform_charge_v0: {
              node_key: "gppe_uniform_charge_v0",
              period: "2026-01-31",
              value: "1850000",
              confidence: "0.91",
              availability: "available",
            },
          },
          panel_inputs: {
            employees_total: {
              node_key: "employees_total",
              period: "2026-01-31",
              value: "36000",
              confidence: "0.95",
              availability: "available",
            },
          },
        },
      ],
      display_map: {},
      factor_catalog: [
        {
          category_id: "labor_efficiency",
          label: "Labor Efficiency & GPPE Trees",
          short_label: "GPPE / Efficiency",
          order: 2,
          description: "GPPE variants",
          factors: [
            {
              key: "gppe_uniform_charge_v0",
              label: "GPPE Uniform Charge (v0)",
              short_label: "GPPE Uniform",
              category_id: "labor_efficiency",
              tags: ["Efficiency", "Root"],
              node_kind: "derived",
              value_kind: "per_employee",
              default_sort: "desc",
              rankable: true,
              formula_op: "÷",
              formula_display: "capital_adjusted_gross_profit ÷ employees_total",
              is_materialized: true,
              description: "Uniform capital charge GPPE",
            },
          ],
        },
      ],
    });
  }
  if (url.includes("/api/v1/entities/trace")) {
    return jsonRes({
      available: true,
      trace_id: "trace:abc123",
      strategy_id: "large_model_value_v0",
      issuer_id: ISSUER_ID,
      label: "NVDA · NVIDIA Corp",
      cutoff_at: "2026-12-30T00:00:00Z",
      corpus_sha256: "a".repeat(64),
      lineage_result_id: "core-result:1",
      lineage_inputs: [
        { key: "gross_profit", value: "90000000000 USD", period: "2026-01-31", knowable_at: "2026-02-26T00:00:00Z" },
      ],
      node_values: [
        {
          node_key: "gppe_uniform_charge_v0",
          period: "2026-01-31",
          value: "1850000",
          unit: "usd_per_employee",
          confidence: "0.91",
          availability_status: "available",
          reason_codes: [],
        },
      ],
      selected_node_key: "gppe_uniform_charge_v0",
      selected_node_meta: {
        key: "gppe_uniform_charge_v0",
        label: "GPPE Uniform Charge (v0)",
        short_label: "GPPE Uniform",
        category_id: "labor_efficiency",
        tags: ["Efficiency"],
        node_kind: "derived",
        value_kind: "per_employee",
        default_sort: "desc",
        rankable: true,
        formula_op: "÷",
        formula_display: "capital_adjusted_gross_profit ÷ employees_total",
        is_materialized: true,
        description: "GPPE uniform",
      },
      consumed_leaf_keys: ["gross_profit", "total_assets", "headcount"],
      available_nodes: [
        {
          key: "gppe_uniform_charge_v0",
          label: "GPPE Uniform Charge (v0)",
          short_label: "GPPE Uniform",
          category_id: "labor_efficiency",
          tags: ["Efficiency"],
          node_kind: "derived",
          value_kind: "per_employee",
          default_sort: "desc",
          rankable: true,
          is_materialized: true,
          description: "",
        },
      ],
      node_period_history: [
        {
          node_key: "gppe_uniform_charge_v0",
          period: "2026-01-31",
          value: "1850000",
          unit: "usd_per_employee",
          confidence: "0.91",
          availability_status: "available",
          reason_codes: [],
        },
      ],
      observation_vintages: [
        {
          observation_id: "normalized-observation:1",
          field_key: "gross_profit",
          semantic_type: "financial-fact",
          value: "90000000000",
          currency: "USD",
          valid_period: "2026-01-31",
          form: "10-K",
          fiscal_year: "2026",
          fiscal_period: "FY",
          filing_date: "2026-02-26",
          accession: "0001045810-26-000012",
          knowable_at: "2026-02-26T00:00:00Z",
          recorded_at: "2026-02-27T01:00:00Z",
          parser_version: "sec-edgar:v2",
          mapping_version: "map:v1",
          is_restatement: false,
          confidence: "0.95",
          freshness_state: "fresh",
          is_active_in_served_head: true,
          source_vintage_id: "source-vintage:1",
          raw_fetch_id: 1042,
          raw_source: "sec_edgar",
          raw_payload_sha256: "b".repeat(64),
          raw_byte_length: 48200,
          evidence_quote: "Gross profit for fiscal year 2026 was $90.0 billion.",
          external_filing_url: "https://www.sec.gov/Archives/edgar/data/1045810/000104581026000012/0001045810-26-000012-index.htm",
        },
        {
          observation_id: "normalized-observation:2",
          field_key: "gross_profit",
          semantic_type: "financial-fact",
          value: "89500000000",
          currency: "USD",
          valid_period: "2026-01-31",
          form: "10-K",
          fiscal_year: "2026",
          fiscal_period: "FY",
          knowable_at: "2026-02-20T00:00:00Z",
          recorded_at: "2026-02-21T01:00:00Z",
          parser_version: "sec-edgar:v1",
          mapping_version: "map:v1",
          is_restatement: true,
          confidence: "0.85",
          freshness_state: "fresh",
          is_active_in_served_head: false,
          source_vintage_id: "source-vintage:2",
          raw_fetch_id: 980,
          raw_source: "sec_edgar",
          raw_payload_sha256: "c".repeat(64),
          raw_byte_length: 46100,
          external_filing_url: "https://www.sec.gov/Archives/edgar/data/1045810/000104581026000012/0001045810-26-000012-index.htm",
        },
      ],
    });
  }
  if (url.includes("/api/v1/entities/")) {
    return jsonRes({
      issuer_id: ISSUER_ID,
      label: "NVDA · NVIDIA Corp",
      governed: true,
      head_age_hours: 4.5,
      head_limit_hours: 72,
      head_freshness: "fresh",
      cutoff_at: "2026-12-30T00:00:00Z",
      basic_info: { primary_ticker: "NVDA", canonical_name: "NVIDIA Corp", market_cap: "3200000000000", close_price: "130.5" },
      decisions: [
        {
          issuer_id: ISSUER_ID,
          label: "NVDA · NVIDIA Corp",
          cutoff_at: "2026-12-30T00:00:00Z",
          outcome: "selected",
          eligible: true,
          tier: "large_model_native",
          rank: 1,
          valuation_basis: "price_to_gross_profit",
          current_multiple: "22.4",
          target_multiple: "30.0",
          valuation_gap: "0.339",
          capital_adjusted_labor_efficiency: "1850000",
          confidence: "0.91",
          availability: "available",
          peg_reason_codes: [],
        },
      ],
      node_values: [],
      themes: [],
      display_map: {},
      peg_conventions: {
        historical_cagr: { convention: "historical_cagr", label: "Historical CAGR", peg: "1.15", peg_rank: 4, reason_codes: [] },
        consensus: { convention: "consensus", label: "Analyst Consensus", peg: null, peg_rank: null, reason_codes: ["growth_convention_unsourced:analyst_consensus"] },
      },
      factor_groups: [
        {
          category_id: "labor_efficiency",
          label: "Labor Efficiency & GPPE Trees",
          short_label: "GPPE / Efficiency",
          order: 2,
          description: "",
          factors: [
            {
              key: "gppe_uniform_charge_v0",
              label: "GPPE Uniform Charge (v0)",
              short_label: "GPPE Uniform",
              category_id: "labor_efficiency",
              tags: [],
              node_kind: "derived",
              value_kind: "per_employee",
              default_sort: "desc",
              rankable: true,
              is_materialized: true,
              description: "",
            },
          ],
        },
      ],
      factor_forest: [
        {
          tree_key: "gppe_uniform",
          title: "GPPE Uniform Capital-Charge Tree (v0)",
          subtitle: "Uniform total-asset capital charge divided by headcount",
          category_id: "labor_efficiency",
          applicable: true,
          applicability_note: "Active branch",
          node_count: 2,
          available_count: 2,
          roots: [
            {
              node_key: "gppe_uniform_charge_v0",
              label: "GPPE Uniform Charge (v0)",
              short_label: "GPPE Uniform",
              category_id: "labor_efficiency",
              tags: ["Efficiency", "Root"],
              node_kind: "derived",
              value_kind: "per_employee",
              value: "1850000",
              period: "2026-01-31",
              confidence: "0.91",
              availability_status: "available",
              reason_codes: [],
              formula_op: "÷",
              formula_display: "capital_adjusted_gross_profit ÷ employees_total",
              rankable: true,
              history_periods_count: 2,
              children: [
                {
                  node_key: "tier",
                  label: "Valuation Tier",
                  short_label: "Tier",
                  category_id: "valuation_composite",
                  tags: ["Categorical"],
                  node_kind: "categorical",
                  value_kind: "enum",
                  value: "large_model_native",
                  availability_status: "available",
                  reason_codes: [],
                  rankable: false,
                  history_periods_count: 1,
                  children: [],
                },
              ],
            },
          ],
        },
      ],
    });
  }
  return jsonRes({});
});

try {
  // Dimension 2: Rankings with server pagination & factor tree picker
  const rankHtml = renderToStaticMarkup(
    await RankingsPage({ searchParams: Promise.resolve({ universe: "sp500", factor_key: "gppe_uniform_charge_v0", page: "1" }) }),
  );
  assert(rankHtml.includes('data-testid="rankings-pagination"'), "RankingsPage renders pagination bar");
  assert(rankHtml.includes('of 500'), "RankingsPage displays total count");
  assert(rankHtml.includes('data-testid="factor-tree-picker-trigger"'), "RankingsPage renders FactorTreePicker trigger");
  assert(rankHtml.includes("$1.85M/emp"), "RankingsPage renders formatted active factor value");
  assert(
    rankHtml.includes(`/research/entities/${encodeURIComponent(ISSUER_ID)}"`),
    "Entity row link must remain query-string free for walk-tree.mjs",
  );

  // Dimension 1: Entity multi-tree forest & 0ms PEG switcher
  const entityHtml = renderToStaticMarkup(
    await EntityDetailPage({ params: Promise.resolve({ id: ISSUER_ID }), searchParams: Promise.resolve({}) }),
  );
  assert(entityHtml.includes('data-testid="entity-factor-forest"'), "EntityDetailPage renders EntityFactorForest");
  assert(entityHtml.includes('data-testid="entity-peg-switcher"'), "EntityDetailPage renders client PEG switcher");
  assert(entityHtml.includes("$1.85M/emp"), "Forest renders per-employee value");
  assert(entityHtml.includes("Large Model Native"), "Forest renders categorical enum node value");
  assert(entityHtml.includes("/research/rankings?factor_key=gppe_uniform_charge_v0"), "Forest links to Dimension 2 leaderboard");
  assert(entityHtml.includes("node_key=gppe_uniform_charge_v0"), "Forest links to Dimension 3 raw vintages");

  // Dimension 3: Multi-vintage provenance & raw fetch pointers
  const traceHtml = renderToStaticMarkup(
    await TracePage({ searchParams: Promise.resolve({ issuer_id: ISSUER_ID, node_key: "gppe_uniform_charge_v0" }) }),
  );
  assert(traceHtml.includes('data-testid="trace-vintage-explorer"'), "TracePage renders TraceVintageExplorer");
  assert(traceHtml.includes("Active in Served Head"), "TracePage highlights active vintage");
  assert(traceHtml.includes("Restatement"), "TracePage marks restatement vintage");
  assert(traceHtml.includes("raw.fetches:1042"), "TracePage shows raw fetch pointer");
  assert(traceHtml.includes("Open SEC EDGAR Filing"), "TracePage renders official SEC EDGAR link");
  assert(traceHtml.includes('data-testid="trace-inputs"'), "TracePage preserves trace-inputs table for walk-tree.mjs");

  console.log("factor-workbench-3d: verified Dimensions 1, 2, and 3 SSR contracts");
} finally {
  __setApiFetch(null);
}
