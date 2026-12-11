"""CF-5 counterfactual acceptance tests for panel formulas, three-tier GPPE, and evaluator PIT parity."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from factors.composite.declarative_evaluator import evaluate_declarative_cutoff
from factors.composite.strategy_evaluator import IssuerInput, LookAheadError, evaluate_cutoff
from factors.composite.three_tier_valuation import three_tier_valuation
from factors.measure import Measure, Money
from factors.panel import (
    EXPR_GPPE_BANKING_TCE_V1,
    EXPR_GPPE_OPERATING_FINANCIAL_V1,
    EXPR_GPPE_UNIFORM_CHARGE_V0,
    EXPR_PRICE_TO_GROSS_PROFIT,
    EXPR_PRICE_TO_SALES,
    PANEL_METRICS,
    IssuerClass,
    build_wide_panel,
    evaluate_panel_expression_decimal,
    evaluate_wide_panel,
    ratio_operands_of,
)
from factors.types import FactorResult, UnitFamily
from truealpha_contracts.metrics import METRICS
from truealpha_contracts.strategy import (
    DeclarativePanelStrategyDefinition,
    GoldenDecisionOutcome,
    LargeModelValueV0Definition,
    load_live_strategy_definition,
)

pytestmark = pytest.mark.contract

_CUTOFF = datetime(2026, 3, 31, 23, 59, 59, tzinfo=UTC)
_KNOWN = datetime(2026, 3, 1, tzinfo=UTC)


def _declarative_definition(
    *, selection_count: int = 3, maximum_input_age_days: int = 455
) -> DeclarativePanelStrategyDefinition:
    payload = {
        "strategy_kind": "declarative_panel_v1",
        "strategy_id": "cf5_panel_parity",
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
        "selection_count": selection_count,
        "min_confidence": "0.60",
        "maximum_input_age_days": maximum_input_age_days,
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
            "quantization": {"decimal_places": 6, "rounding": "half_even"},
        },
    }
    return DeclarativePanelStrategyDefinition.model_validate_json(json.dumps(payload))


def _live_v0_definition() -> LargeModelValueV0Definition:
    base = load_live_strategy_definition()
    return base.model_copy(update={"selection": base.selection.model_copy(update={"selection_count": 3})})


def _issuer(
    iid: str,
    *,
    gp: Decimal = Decimal("1000"),
    headcount: Decimal = Decimal("10"),
    revenue: Decimal = Decimal("5000"),
    issuer_class: IssuerClass | None = IssuerClass.NON_FINANCIAL,
    knowable_at: dict[str, datetime] | None = None,
    period: str = "2026-02-28",
    price_measure: Measure | None = None,
) -> IssuerInput:
    price_val: Measure | Decimal = price_measure if price_measure is not None else Decimal("10")
    records: dict[str, tuple[Measure | Decimal, Decimal]] = {
        "gross_profit": (
            Measure(value=gp, unit=Money(currency="USD"), period=period, knowable_at=_KNOWN, subject=iid),
            Decimal("0.9"),
        ),
        "pre_provision_profit": (
            Measure(value=gp, unit=Money(currency="USD"), period=period, knowable_at=_KNOWN, subject=iid),
            Decimal("0.9"),
        ),
        "total_assets": (
            Measure(value=Decimal("2000"), unit=Money(currency="USD"), period=period, knowable_at=_KNOWN, subject=iid),
            Decimal("0.9"),
        ),
        "stockholders_equity": (
            Measure(value=Decimal("1000"), unit=Money(currency="USD"), period=period, knowable_at=_KNOWN, subject=iid),
            Decimal("0.9"),
        ),
        "preferred_stock_value": (
            Measure(value=Decimal("0"), unit=Money(currency="USD"), period=period, knowable_at=_KNOWN, subject=iid),
            Decimal("0.9"),
        ),
        "goodwill": (
            Measure(value=Decimal("0"), unit=Money(currency="USD"), period=period, knowable_at=_KNOWN, subject=iid),
            Decimal("0.9"),
        ),
        "intangible_assets_net_excluding_goodwill": (
            Measure(value=Decimal("0"), unit=Money(currency="USD"), period=period, knowable_at=_KNOWN, subject=iid),
            Decimal("0.9"),
        ),
        "headcount": (headcount, Decimal("0.9")),
        "revenue": (
            Measure(value=revenue, unit=Money(currency="USD"), period=period, knowable_at=_KNOWN, subject=iid),
            Decimal("0.9"),
        ),
        "last_close": (price_val, Decimal("0.9")),
        "shares_outstanding": (Decimal("100"), Decimal("0.9")),
    }
    default_known = {k: _KNOWN for k in records}
    return IssuerInput(
        issuer_id=iid,
        records=records,
        knowable_at=knowable_at if knowable_at is not None else default_known,
        issuer_class=issuer_class,
    )


def test_panel_polars_and_decimal_parity_across_all_gppe_variants_and_edge_cases() -> None:
    row_nonfin: dict[str, Any] = {
        "issuer_id": "issuer:cik:0000000001",
        "period": "2026-03-31",
        "issuer_class": IssuerClass.NON_FINANCIAL.value,
        "gross_profit": -500000.0,
        "pre_provision_profit": -450000.0,
        "total_assets": 2000000.0,
        "financial_returns": 50000.0,
        "risk_free_rate": 0.04,
        "employees_total": 10.0,
        "price": 25.0,
        "shares_outstanding": 1000.0,
        "revenue": 10000.0,
    }
    row_fin: dict[str, Any] = {
        "issuer_id": "issuer:cik:0000000002",
        "period": "2026-03-31",
        "issuer_class": IssuerClass.FINANCIAL.value,
        "gross_profit": 800000.0,
        "pre_provision_profit": -400000.0,
        "bank_net_revenue": 600000.0,
        "total_assets": 2000000.0,
        "stockholders_equity": 1000000.0,
        "preferred_stock_value": 50000.0,
        "goodwill": 100000.0,
        "intangible_assets_net_excluding_goodwill": 50000.0,
        "risk_free_rate": 0.04,
        "employees_total": 10.0,
        "price": 25.0,
        "shares_outstanding": 1000.0,
        "revenue": 10000.0,
    }
    evaluated = evaluate_wide_panel(
        build_wide_panel([row_nonfin, row_fin]),
        targets=(
            "gppe_uniform_charge_v0",
            "gppe_banking_tce_v1",
            "gppe_operating_financial_v1",
            "price_to_sales",
            "price_to_gross_profit",
        ),
        include_confidence=False,
    )
    nf_row = evaluated.filter(evaluated["issuer_id"] == "issuer:cik:0000000001").row(0, named=True)
    fin_row = evaluated.filter(evaluated["issuer_id"] == "issuer:cik:0000000002").row(0, named=True)

    nf_dec_inputs = {k: Decimal(str(v)) for k, v in row_nonfin.items() if isinstance(v, (int, float))}
    fin_dec_inputs = {k: Decimal(str(v)) for k, v in row_fin.items() if isinstance(v, (int, float))}

    for col, expr in (
        ("gppe_uniform_charge_v0", EXPR_GPPE_UNIFORM_CHARGE_V0),
        ("gppe_operating_financial_v1", EXPR_GPPE_OPERATING_FINANCIAL_V1),
        ("price_to_sales", EXPR_PRICE_TO_SALES),
    ):
        dec_val = evaluate_panel_expression_decimal(expr, nf_dec_inputs, issuer_class=IssuerClass.NON_FINANCIAL)
        assert dec_val is not None
        assert nf_row[col] == pytest.approx(float(dec_val), abs=1e-9, rel=1e-9)

    assert nf_row["price_to_gross_profit"] is None
    assert (
        evaluate_panel_expression_decimal(
            EXPR_PRICE_TO_GROSS_PROFIT, nf_dec_inputs, issuer_class=IssuerClass.NON_FINANCIAL
        )
        is None
    )

    for col, expr in (
        ("gppe_uniform_charge_v0", EXPR_GPPE_UNIFORM_CHARGE_V0),
        ("gppe_banking_tce_v1", EXPR_GPPE_BANKING_TCE_V1),
        ("gppe_operating_financial_v1", EXPR_GPPE_OPERATING_FINANCIAL_V1),
    ):
        dec_val = evaluate_panel_expression_decimal(expr, fin_dec_inputs, issuer_class=IssuerClass.FINANCIAL)
        assert dec_val is not None
        assert fin_row[col] == pytest.approx(float(dec_val), abs=1e-9, rel=1e-9)

    zero_headcount = {**nf_dec_inputs, "employees_total": Decimal("0")}
    assert evaluate_panel_expression_decimal(EXPR_GPPE_UNIFORM_CHARGE_V0, zero_headcount) is None
    assert ratio_operands_of(PANEL_METRICS["gppe_operating_financial_v1"]) == (
        "capital_adjusted_operating_financial",
        "employees_total",
    )


def test_three_tier_valuation_accepts_gppe_operating_financial_v1() -> None:
    definition = load_live_strategy_definition()
    res = three_tier_valuation(
        [
            FactorResult(
                factor="gppe_operating_financial_v1",
                entity_id="issuer:fin",
                value=Decimal("250000"),
                unit_family=UnitFamily.PER_EMPLOYEE,
                confidence=Decimal("0.9"),
                as_of=_CUTOFF,
                data_availability="verified",
            ),
            FactorResult(
                factor=definition.valuation_basis.value,
                entity_id="issuer:fin",
                value=Decimal("2.5"),
                unit_family=UnitFamily.RATIO,
                confidence=Decimal("0.9"),
                as_of=_CUTOFF,
                data_availability="verified",
            ),
        ],
        entity_id="issuer:fin",
        as_of=_CUTOFF,
        definition=definition,
    )
    assert res.value is not None and not res.flags


def test_evaluators_share_pit_lookahead_staleness_missing_class_and_remainder_weights() -> None:
    dec_def = _declarative_definition(selection_count=3)
    v0_def = _live_v0_definition()

    # 1. Look-ahead at cutoff + 1s raises LookAheadError in BOTH evaluators
    future_issuer = _issuer(
        "issuer:future",
        knowable_at={**_issuer("issuer:future").knowable_at, "gross_profit": _CUTOFF + timedelta(seconds=1)},
    )
    with pytest.raises(LookAheadError):
        evaluate_cutoff([future_issuer], definition=v0_def, cutoff_at=_CUTOFF, risk_free_rate=Decimal("0.04"))
    with pytest.raises(LookAheadError):
        evaluate_declarative_cutoff(
            [future_issuer], definition=dec_def, cutoff_at=_CUTOFF, risk_free_rate=Decimal("0.04")
        )

    # 2. Missing knowable_at for required input raises ValueError in BOTH evaluators
    no_know_issuer = _issuer("issuer:noknow", knowable_at={"headcount": _KNOWN})
    with pytest.raises(ValueError, match="knowable_at lacks"):
        evaluate_cutoff([no_know_issuer], definition=v0_def, cutoff_at=_CUTOFF, risk_free_rate=Decimal("0.04"))
    with pytest.raises(ValueError, match="knowable_at lacks"):
        evaluate_declarative_cutoff(
            [no_know_issuer], definition=dec_def, cutoff_at=_CUTOFF, risk_free_rate=Decimal("0.04")
        )

    # 3. Stale knowable_at, stale fiscal period, missing issuer_class, unit mismatch, and N=3 remainder weights
    stale_known = _CUTOFF - timedelta(days=500)
    stale_input_issuer = _issuer(
        "issuer:stale_in", knowable_at={k: stale_known for k in _issuer("issuer:stale_in").knowable_at}
    )
    stale_period_issuer = _issuer("issuer:stale_pd", period="2020-12-31")
    no_class_issuer = _issuer("issuer:noclass", issuer_class=None)
    eur_price_issuer = _issuer(
        "issuer:unit_err",
        price_measure=Measure(
            value=Decimal("10"),
            unit=Money(currency="EUR"),  # wrong Unit for price (expects PerUnit), triggers UnitMismatchError
            period="2026-02-28",
            knowable_at=_KNOWN,
            subject="issuer:unit_err",
        ),
    )
    selected_issuers = [
        _issuer("issuer:sel_1", gp=Decimal("900")),
        _issuer("issuer:sel_2", gp=Decimal("800")),
        _issuer("issuer:sel_3", gp=Decimal("700")),
    ]
    batch = [*selected_issuers, stale_input_issuer, stale_period_issuer, no_class_issuer, eur_price_issuer]

    v0_res = {
        d.issuer_id: d
        for d in evaluate_cutoff(batch, definition=v0_def, cutoff_at=_CUTOFF, risk_free_rate=Decimal("0.04"))
    }
    dec_res = {
        d.issuer_id: d
        for d in evaluate_declarative_cutoff(
            batch, definition=dec_def, cutoff_at=_CUTOFF, risk_free_rate=Decimal("0.04")
        )
    }

    assert v0_res["issuer:noclass"].outcome is GoldenDecisionOutcome.EXCLUDED
    assert dec_res["issuer:noclass"].exclusion_reason == "missing_issuer_class"
    assert dec_res["issuer:stale_in"].exclusion_reason == "stale_required_input"
    assert dec_res["issuer:stale_pd"].exclusion_reason == "stale_period"
    assert v0_res["issuer:unit_err"].outcome is GoldenDecisionOutcome.EXCLUDED
    assert dec_res["issuer:unit_err"].exclusion_reason == "unit_mismatch"

    v0_weights = [d.target_weight for d in v0_res.values() if d.outcome is GoldenDecisionOutcome.SELECTED]
    dec_weights = [d.target_weight for d in dec_res.values() if d.outcome is GoldenDecisionOutcome.SELECTED]
    assert len(v0_weights) == 3 and sum((w for w in v0_weights if w is not None), Decimal(0)) == Decimal("1.000000")
    assert len(dec_weights) == 3 and sum((w for w in dec_weights if w is not None), Decimal(0)) == Decimal("1.000000")


def test_panel_input_metrics_match_registry_unit_family() -> None:
    from factors.panel import metric_of

    mismatches = [
        (spec.key, spec.unit, METRICS[metric_name].unit_family)
        for spec in PANEL_METRICS.values()
        if spec.is_input
        and (metric_name := metric_of(spec)) in METRICS
        and spec.unit != METRICS[metric_name].unit_family
    ]
    assert mismatches == []


def test_strategy_evaluator_banking_missing_preferred_stock_evaluates_with_zero_default() -> None:
    """Banking issuers missing `preferred_stock_value` remain eligible in both evaluators with intact min confidence (#2066)."""
    v0_def = _live_v0_definition()
    dec_def = _declarative_definition(selection_count=1).model_copy(update={"rank_metric": "gppe_banking_tce_v1"})

    bank = _issuer("issuer:bank_no_pref", issuer_class=IssuerClass.FINANCIAL)
    records = {k: v for k, v in bank.records.items() if k != "preferred_stock_value"}
    knowable_at = {k: v for k, v in bank.knowable_at.items() if k != "preferred_stock_value"}
    bank_no_pref = IssuerInput(
        issuer_id=bank.issuer_id,
        records=records,
        knowable_at=knowable_at,
        issuer_class=IssuerClass.FINANCIAL,
    )

    [v0_decision] = evaluate_cutoff(
        [bank_no_pref], definition=v0_def, cutoff_at=_CUTOFF, risk_free_rate=Decimal("0.04")
    )
    assert v0_decision.eligible is True
    assert v0_decision.outcome is GoldenDecisionOutcome.SELECTED
    assert v0_decision.labor_efficiency_metric == "gppe_banking_tce_v1"
    assert v0_decision.capital_adjusted_labor_efficiency == Decimal("96.000000")
    assert v0_decision.confidence == Decimal("0.9")

    [dec_decision] = evaluate_declarative_cutoff(
        [bank_no_pref], definition=dec_def, cutoff_at=_CUTOFF, risk_free_rate=Decimal("0.04")
    )
    assert dec_decision.eligible is True
    assert dec_decision.outcome is GoldenDecisionOutcome.SELECTED
    assert dec_decision.exclusion_reason is None
    assert dec_decision.confidence == Decimal("0.9")
