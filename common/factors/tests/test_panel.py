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


def test_banking_tce_defaults_missing_preferred_stock_value_to_zero() -> None:
    """Missing or None `preferred_stock_value` defaults to 0 across all panel evaluators while preserving _SHA_TCE."""
    from factors.panel import (
        _SHA_TCE,
        EXPR_GPPE_BANKING_TCE_V1,
        PANEL_METRICS,
        variant_sha256,
    )

    assert PANEL_METRICS["preferred_stock_value"].default_when_missing == Decimal("0")
    assert variant_sha256(GPPE_BANKING_TCE_SPEC) == _SHA_TCE

    inputs = {
        "pre_provision_profit": Decimal("900000"),
        "risk_free_rate": Decimal("0.04"),
        "employees_total": Decimal("10"),
        "stockholders_equity": Decimal("1200000"),
        "goodwill": Decimal("100000"),
        "intangible_assets_net_excluding_goodwill": Decimal("50000"),
    }
    variant_eval = evaluate_panel_variant(GPPE_BANKING_TCE_SPEC, issuer_class=IssuerClass.FINANCIAL, inputs=inputs)
    # TCE = 1,200,000 - (0 + 100,000 + 50,000) = 1,050,000; charge = 42,000; GPPE = (900,000 - 42,000) / 10 = 85,800
    expected = Decimal("85800")
    assert variant_eval.values["gppe_banking_tce_v1"] == expected

    direct_eval = evaluate_panel_expression_decimal(
        EXPR_GPPE_BANKING_TCE_V1,
        {**inputs, "preferred_stock_value": None},
        issuer_class=IssuerClass.FINANCIAL,
    )
    assert direct_eval == expected

    wide = build_wide_panel(
        [
            {
                "issuer_id": "issuer:cik:0000000003",
                "period": "2026-09-30",
                "issuer_class": IssuerClass.FINANCIAL.value,
                **{k: float(v) for k, v in inputs.items()},
                "conf__pre_provision_profit": 0.9,
                "conf__employees_total": 0.9,
                "conf__stockholders_equity": 0.85,
                "conf__goodwill": 0.9,
                "conf__intangible_assets_net_excluding_goodwill": 0.9,
            }
        ]
    )
    wide_row = evaluate_wide_panel(wide, targets=("gppe_banking_tce_v1",), include_confidence=True).row(0, named=True)
    assert wide_row["gppe_banking_tce_v1"] == pytest.approx(float(expected), rel=1e-12)
    assert wide_row["conf__gppe_banking_tce_v1"] == pytest.approx(0.85)


def test_factor_catalog_matches_polars_panel_expression_dependencies() -> None:
    """Declarative forest DAG in truealpha_contracts.metrics must stay 1:1 with Polars PANEL_EXPRESSIONS."""
    from factors.panel import PANEL_EXPRESSIONS, consumed_columns
    from truealpha_contracts.metrics import (
        FACTOR_CATALOG,
        leaf_source_fields_for_factor,
        resolve_factor_catalog_entry,
    )

    for key, expr in PANEL_EXPRESSIONS.items():
        assert key in FACTOR_CATALOG, f"PANEL_EXPRESSIONS key {key!r} missing from FACTOR_CATALOG"
        entry = resolve_factor_catalog_entry(key)
        assert set(entry.children) == set(consumed_columns(expr)), (
            f"{key}: catalog children {entry.children} != consumed_columns {consumed_columns(expr)}"
        )

    assert "headcount" in leaf_source_fields_for_factor("gppe_uniform_charge_v0")
    assert "gross_profit" in leaf_source_fields_for_factor("gppe_uniform_charge_v0")
    assert "total_assets" in leaf_source_fields_for_factor("gppe_uniform_charge_v0")
    dyn = resolve_factor_catalog_entry("custom_experimental_alpha", unit="pct")
    assert dyn.category_id == "extended_factors"
    assert dyn.value_kind.value == "percentage"
