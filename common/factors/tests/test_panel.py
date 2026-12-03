"""Parity and edge-case tests for unified panel.py expressions and evaluators (#1610)."""

from __future__ import annotations

from decimal import Decimal

import pytest
from factors.panel import (
    EXPR_GPPE_UNIFORM_CHARGE_V0,
    EXPR_PRICE_TO_GROSS_PROFIT,
    EXPR_PRICE_TO_SALES,
    GPPE_BANKING_TCE_SPEC,
    GPPE_V0_SPEC,
    IssuerClass,
    build_wide_panel,
    evaluate_panel_expression_decimal,
    evaluate_panel_variant,
    evaluate_wide_panel,
)

pytestmark = pytest.mark.contract


def test_evaluate_panel_expression_decimal_matches_polars_wide_panel_for_market_ratios() -> None:
    inputs = {
        "price": Decimal("150.25"),
        "shares_outstanding": Decimal("1000000"),
        "revenue": Decimal("50000000"),
        "gross_profit": Decimal("30000000"),
    }
    ps_dec = evaluate_panel_expression_decimal(EXPR_PRICE_TO_SALES, inputs)
    pgp_dec = evaluate_panel_expression_decimal(EXPR_PRICE_TO_GROSS_PROFIT, inputs)
    assert ps_dec == Decimal("3.005")
    assert pgp_dec == Decimal("5.008333333333333333333333333333333")

    panel = build_wide_panel(
        [
            {
                "issuer_id": "issuer:cik:0000000001",
                "period": "2026-09-30",
                "issuer_class": IssuerClass.NON_FINANCIAL.value,
                **{k: float(v) for k, v in inputs.items()},
                "conf__price": 0.9,
                "conf__shares_outstanding": 0.85,
                "conf__revenue": 0.95,
                "conf__gross_profit": 0.8,
            }
        ]
    )
    evaluated = evaluate_wide_panel(panel, targets=("price_to_sales", "price_to_gross_profit"), include_confidence=True)
    row = evaluated.row(0, named=True)
    assert row["price_to_sales"] == pytest.approx(float(ps_dec), rel=1e-12)
    assert row["price_to_gross_profit"] == pytest.approx(float(pgp_dec), rel=1e-12)
    assert row["conf__price_to_sales"] == pytest.approx(0.85)
    assert row["conf__price_to_gross_profit"] == pytest.approx(0.8)


def test_evaluate_panel_expression_decimal_handles_nonpositive_and_missing_inputs() -> None:
    assert (
        evaluate_panel_expression_decimal(
            EXPR_PRICE_TO_SALES, {"price": Decimal("0"), "shares_outstanding": Decimal("10"), "revenue": Decimal("5")}
        )
        is None
    )
    assert (
        evaluate_panel_expression_decimal(
            EXPR_PRICE_TO_SALES, {"price": Decimal("10"), "shares_outstanding": Decimal("10"), "revenue": Decimal("0")}
        )
        is None
    )
    assert (
        evaluate_panel_expression_decimal(
            EXPR_PRICE_TO_SALES, {"price": Decimal("10"), "shares_outstanding": None, "revenue": Decimal("5")}
        )
        is None
    )


def test_evaluate_panel_expression_decimal_resolves_derived_gppe_tree_parity() -> None:
    inputs = {
        "gross_profit": Decimal("1000000"),
        "pre_provision_profit": Decimal("900000"),
        "total_assets": Decimal("5000000"),
        "risk_free_rate": Decimal("0.04"),
        "employees_total": Decimal("10"),
        "stockholders_equity": Decimal("1200000"),
        "preferred_stock_value": Decimal("0"),
        "goodwill": Decimal("100000"),
        "intangible_assets_net_excluding_goodwill": Decimal("50000"),
    }
    variant_eval = evaluate_panel_variant(GPPE_V0_SPEC, issuer_class=IssuerClass.NON_FINANCIAL, inputs=inputs)
    direct_eval = evaluate_panel_expression_decimal(
        EXPR_GPPE_UNIFORM_CHARGE_V0, inputs, issuer_class=IssuerClass.NON_FINANCIAL
    )
    assert direct_eval == variant_eval.values["gppe_uniform_charge_v0"]
    assert direct_eval == Decimal("80000")

    bank_variant = evaluate_panel_variant(GPPE_BANKING_TCE_SPEC, issuer_class=IssuerClass.FINANCIAL, inputs=inputs)
    wide = build_wide_panel(
        [
            {
                "issuer_id": "issuer:cik:0000000002",
                "period": "2026-09-30",
                "issuer_class": IssuerClass.FINANCIAL.value,
                **{k: float(v) for k, v in inputs.items()},
            }
        ]
    )
    wide_row = evaluate_wide_panel(wide, targets=("gppe_banking_tce_v1",), include_confidence=False).row(0, named=True)
    assert wide_row["gppe_banking_tce_v1"] == pytest.approx(
        float(bank_variant.values["gppe_banking_tce_v1"]), rel=1e-12
    )
