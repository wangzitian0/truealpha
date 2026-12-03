# Deepening & Backtest Confidence Flywheel

More token budget improves research coverage, lowers unverified variance, and strengthens backtest statistical validity without compromising point-in-time discipline (`#1994`–`#1997`).

## End-to-End Loop

1. **Targeted LLM Deepening (`deepen_uncertain_cells_pipeline`)**:
   - Scans low-confidence/incomplete cells at the active run (`headcount`, `segment_revenue`, `company_guidance`, `supply_chain`) under the environment's `llm` ledger capacity.
   - Records structured guidance facts into append-only `staging.company_guidance_facts` (`#1995`).
2. **Guidance & Factor Propagation**:
   - Projects `peg_guidance` inputs for `factors.base.peg`, updating `mart.strategy_decisions` with continuous `0-1` confidence scores (`#1995`).
3. **Total-Return & Statistical Backtest Validation (`#1997`)**:
   - `factors.backtest.engine` combines unadjusted bars, split ratios, explicit `staging.market_dividends` cash events, and point-in-time 3-month U.S. Treasury risk-free rates.
   - Persists walk-forward OOS Sharpe, PSR, DSR, and stationary bootstrap intervals in `mart.backtest_runs.metrics_payload.statistical_validation`.
4. **Verified Presentation (`research_cards`)**:
   - Materializes prompt-driven `1080x1440` Xiaohongshu HTML cards validated byte-for-fact by `verify_card_html` before persistence (`library_card_export`).

## Not here

- No unbudgeted LLM calls outside `api_call_ledger` and `CapacityGate` (`apps/data-engine`).
- No unverified or model-invented numeric figures in rendered cards (`verify_card_html` fails closed).
- No look-ahead risk-free rates, adjusted-close + dividend double-counting, or mutating historic vintages in place.
