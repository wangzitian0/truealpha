"""Tests for Wave 4B dividends, PIT risk-free Sharpe, DSR statistics, and declarative panel strategies (#1996)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from factors.backtest import (
    CLAIM_CEILING_TOTAL_RETURN,
    Bar,
    DividendEvent,
    ExecutionRules,
    PriceBook,
    SplitEvent,
    TargetPortfolio,
    evaluate_backtest_statistics,
    performance,
    simulate,
)
from factors.backtest.engine import Valuation
from factors.composite.declarative_evaluator import evaluate_declarative_cutoff
from factors.composite.strategy_evaluator import IssuerInput
from factors.panel import IssuerClass
from truealpha_contracts.strategy import (
    DecimalQuantization,
    DeclarativePanelStrategyDefinition,
    GoldenDecisionOutcome,
    QuarterlyCutoffSchedule,
    parse_strategy_definition_json,
)

pytestmark = pytest.mark.contract


def _rules() -> ExecutionRules:
    return ExecutionRules(
        lag_sessions=1,
        cost_rate=Decimal("0"),
        weight_quantization=DecimalQuantization(decimal_places=4, rounding="half_even"),
    )


def test_explicit_cash_dividends_credit_cash_after_splits_and_lift_nav() -> None:
    s1 = date(2026, 4, 1)  # fill session
    s2 = date(2026, 4, 2)  # 2:1 split
    s3 = date(2026, 4, 3)  # ex-div $0.50 per post-split share
    bars = {
        "AAA": {
            s1: Bar(Decimal("100"), Decimal("100")),
            s2: Bar(Decimal("50"), Decimal("50")),
            s3: Bar(Decimal("50"), Decimal("50")),
        }
    }
    target = TargetPortfolio(datetime(2026, 3, 31, 23, 59, 59, tzinfo=UTC), {"AAA": Decimal("1")})

    no_div_book = PriceBook(bars=bars, splits=(SplitEvent("AAA", s2, 2, 1),))
    sym_no_div = simulate(no_div_book, [target], _rules(), capital=Decimal("1000"))

    with_div_book = PriceBook(
        bars=bars,
        splits=(SplitEvent("AAA", s2, 2, 1),),
        dividends=(DividendEvent("AAA", s3, Decimal("0.50")),),
    )
    sym_div = simulate(with_div_book, [target], _rules(), capital=Decimal("1000"))

    # 10 shares bought on s1 -> split to 20 shares on s2 -> $10 cash credited on s3!
    assert len(sym_div.dividends_applied) == 1
    assert sym_div.dividends_applied[0].shares_held == Decimal("20")
    assert sym_div.total_dividends_received == Decimal("10.00")
    assert sym_div.valuations[-1].value == Decimal("1010.00")
    assert sym_div.valuations[-1].cum_nav > sym_no_div.valuations[-1].cum_nav
    assert CLAIM_CEILING_TOTAL_RETURN == "total_return_explicit_splits_and_cash_dividends"


def test_pit_risk_free_sharpe_and_anti_overfitting_statistics_and_dsr_monotonicity() -> None:
    start = date(2025, 1, 2)
    vals: list[Valuation] = []
    nav = Decimal("1.0")
    for idx in range(90):
        # Smooth upward zigzag to test positive mean, variance, skewness, IS/OOS.
        step = Decimal("0.0035") if idx % 3 != 0 else Decimal("-0.0015")
        nav = (nav * (Decimal("1") + step)).quantize(Decimal("0.000001"))
        vals.append(
            Valuation(
                session=start + timedelta(days=idx),
                value=nav * Decimal("1000000"),
                cum_nav=nav,
                drawdown=Decimal("0"),
                gross_exposure=Decimal("0.98"),
                cash_weight=Decimal("0.02"),
            )
        )

    perf_rf0 = performance(vals)
    perf_rf4 = performance(vals, risk_free_annual=Decimal("0.04"))
    assert perf_rf0.sharpe is not None and perf_rf4.sharpe is not None
    assert perf_rf4.sharpe < perf_rf0.sharpe

    s1 = evaluate_backtest_statistics(vals, risk_free_annual=Decimal("0.04"), trial_count=1, n_bootstrap=100)
    s20 = evaluate_backtest_statistics(vals, risk_free_annual=Decimal("0.04"), trial_count=20, n_bootstrap=100)
    s100 = evaluate_backtest_statistics(vals, risk_free_annual=Decimal("0.04"), trial_count=100, n_bootstrap=100)

    # Seeded bootstrap must be strictly deterministic.
    s1_repeat = evaluate_backtest_statistics(vals, risk_free_annual=Decimal("0.04"), trial_count=1, n_bootstrap=100)
    assert s1.bootstrap_95_ci == s1_repeat.bootstrap_95_ci
    assert s1.walk_forward is not None and s1.walk_forward.is_sessions == 54 and s1.walk_forward.oos_sessions == 36
    assert s1.t_stat is not None and s1.p_value is not None
    assert s1.deflated_sharpe.deflated_sharpe is not None
    assert s20.deflated_sharpe.deflated_sharpe is not None
    assert s100.deflated_sharpe.deflated_sharpe is not None
    assert (
        s1.deflated_sharpe.deflated_sharpe
        >= s20.deflated_sharpe.deflated_sharpe
        >= s100.deflated_sharpe.deflated_sharpe
    )


def test_declarative_panel_strategy_rejects_unsafe_metrics_and_ranks_cleanly() -> None:
    base_payload = {
        "strategy_kind": "declarative_panel_v1",
        "strategy_id": "panel_gppe_q1",
        "definition_version": "1.0.0",
        "universe": "topt",
        "schedule": {
            "rule_id": "calendar_quarter_end_utc",
            "first_cutoff_at": "2026-03-31T23:59:59Z",
            "cutoff_inclusive": True,
        },
        "filters": [{"metric": "price_to_sales", "op": "<", "threshold": "10"}],
        "rank_metric": "gppe_uniform_charge_v0",
        "rank_direction": "desc",
        "selection_count": 1,
        "min_confidence": "0.60",
        "execution": {
            "rule_id": "next_eligible_market_session_open",
            "lag_sessions": 1,
            "price_field": "unadjusted_open",
            "unfilled_order_behavior": "remain_cash",
        },
        "transaction_cost": {"rule_id": "per_side_notional_basis_points", "basis_points": "5"},
        "total_return": {
            "rule_id": "unadjusted_bars_explicit_corporate_actions",
            "price_basis": "unadjusted",
            "corporate_action_processing": "explicit_event_lifecycle_once",
            "adjusted_prices_affect_returns": False,
        },
        "sizing": {
            "rule_id": "equal_weight_selected",
            "empty_selection_behavior": "retain_all_cash",
            "quantization": {"decimal_places": 4, "rounding": "half_even"},
        },
    }
    bad = {**base_payload, "rank_metric": "__import__('os').system('id')"}
    with pytest.raises(ValueError, match="unsupported rank_metric"):
        DeclarativePanelStrategyDefinition.model_validate(bad)

    parsed = parse_strategy_definition_json(json.dumps(base_payload))
    assert isinstance(parsed, DeclarativePanelStrategyDefinition)
    assert isinstance(parsed.schedule, QuarterlyCutoffSchedule)

    cutoff = datetime(2026, 3, 31, 23, 59, 59, tzinfo=UTC)
    known = datetime(2026, 3, 1, tzinfo=UTC)

    def _mk_issuer(iid: str, gp: str, headcount: str, rev: str, conf: str = "0.9") -> IssuerInput:
        c = Decimal(conf)
        return IssuerInput(
            issuer_id=iid,
            records={
                "gross_profit": (Decimal(gp), c),
                "total_assets": (Decimal("1000"), c),
                "headcount": (Decimal(headcount), c),
                "revenue": (Decimal(rev), c),
                "last_close": (Decimal("10"), c),
                "shares_outstanding": (Decimal("100"), c),
            },
            knowable_at={
                k: known
                for k in ("gross_profit", "total_assets", "headcount", "revenue", "last_close", "shares_outstanding")
            },
            issuer_class=IssuerClass.NON_FINANCIAL,
        )

    decisions = evaluate_declarative_cutoff(
        [
            _mk_issuer("issuer:high_gppe", "600", "10", "500"),
            _mk_issuer("issuer:low_gppe", "300", "20", "500"),
            _mk_issuer("issuer:low_conf", "900", "10", "500", conf="0.40"),
            _mk_issuer("issuer:expensive", "900", "10", "50"),  # P/S = 1000/50 = 20 >= 10 rejected
        ],
        definition=parsed,
        cutoff_at=cutoff,
        risk_free_rate=Decimal("0.04"),
    )
    by_id = {d.issuer_id: d for d in decisions}
    assert by_id["issuer:high_gppe"].outcome is GoldenDecisionOutcome.SELECTED
    assert by_id["issuer:high_gppe"].target_weight == Decimal("1.0000")
    assert by_id["issuer:low_gppe"].outcome is GoldenDecisionOutcome.RANKED_BEYOND_SELECTION_COUNT
    assert by_id["issuer:low_conf"].exclusion_reason == "below_confidence_floor"
    assert by_id["issuer:expensive"].exclusion_reason == "filter_rejected:price_to_sales"
