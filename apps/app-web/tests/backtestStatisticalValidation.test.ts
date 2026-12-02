/**
 * #1996: Backtest statistical validation, PIT Treasury Sharpe subtitle, and dividend helpers.
 */

import type { BacktestRun } from "../src/client/api";
import {
  sharpeRiskFreeSubtitle,
  statisticalValidationSummary,
  totalDividendsReceived,
} from "../src/components/backtest-basis";

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}

const sampleRun: BacktestRun = {
  run_id: "backtest-run:abc",
  strategy_key: "large_model_value_v0",
  strategy_version: "1.1.0",
  universe_id: "strategy-backtest-inputs:10-symbols:abcd",
  start_date: "2024-01-02",
  end_date: "2026-04-01",
  status: "succeeded",
  cagr_monthly: "0.22",
  sharpe_daily: "1.45",
  max_dd_daily: "0.14",
  vol_daily: "0.16",
  turnover_monthly: "0.08",
  calmar_daily: "1.57",
  benchmark_cagr: "0.15",
  benchmark_max_dd: "0.18",
  price_basis: "unadjusted_open_explicit_splits",
  claim_ceiling: "total_return_explicit_splits_and_cash_dividends",
  benchmark_rule: "equal_weight_buy_and_hold_first_cutoff_issuers",
  definition_content_sha256: "0".repeat(64),
  executed_at: "2026-04-02T00:00:00Z",
  created_at: "2026-04-02T00:00:01Z",
  metrics_payload: {
    sharpe_risk_free: { series_id: "DGS3MO", value: "0.0425" },
    total_dividends_received: "1245.50",
    statistical_validation: {
      observations: 250,
      t_stat: "2.4100",
      p_value: "0.015950",
      walk_forward: {
        is_sessions: 150,
        oos_sessions: 100,
        is_cagr: "0.2400",
        oos_cagr: "0.1900",
        is_sharpe: "1.5200",
        oos_sharpe: "1.3100",
        is_max_drawdown: "0.1100",
        oos_max_drawdown: "0.1400",
        oos_sharpe_retention: "0.8618",
      },
      bootstrap_95_ci: {
        n_resamples: 500,
        sharpe_ci_low: "0.6200",
        sharpe_ci_high: "2.2400",
        cagr_ci_low: "0.0900",
        cagr_ci_high: "0.3500",
      },
      deflated_sharpe: {
        probabilistic_sharpe: "0.9410",
        deflated_sharpe: "0.4200",
        expected_max_null_sharpe: "1.1800",
        trial_count: 15,
      },
    },
  },
};

assert(
  sharpeRiskFreeSubtitle(sampleRun) === "PIT 3M Treasury 4.25% (DGS3MO)",
  "Expected PIT 3M Treasury subtitle",
);
assert(totalDividendsReceived(sampleRun) === "1245.50", "Expected total dividends string");

const legacyRun: BacktestRun = { ...sampleRun, metrics_payload: {} };
assert(sharpeRiskFreeSubtitle(legacyRun) === "Risk-adjusted (rf=0)", "Expected legacy fallback subtitle");
assert(totalDividendsReceived(legacyRun) === null, "Expected null dividends on legacy run");

const parsed = statisticalValidationSummary(sampleRun);
assert(parsed !== null, "Expected statistical validation summary");
assert(parsed.trialCount === 15, "Expected trial count 15");
assert(parsed.deflatedSharpe === "0.4200", "Expected DSR 0.4200");
assert(parsed.oosSharpeRetention === "0.8618", "Expected OOS Sharpe retention 0.8618");
assert(parsed.sharpeCiLow === "0.6200", "Expected Sharpe CI low 0.6200");
