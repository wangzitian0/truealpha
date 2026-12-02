"""Tests for GrowthConvention.COMPANY_GUIDANCE PEG (#1994)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from factors.base.peg import peg
from factors.composite.strategy_evaluator import IssuerInput, evaluate_cutoff
from factors.measure import measure_for_input_key
from factors.panel import IssuerClass, uniform_tree_pins
from factors.types import Fact, GrowthConvention
from truealpha_contracts.fiscal_period import encode_annual
from truealpha_contracts.metrics import METRICS
from truealpha_contracts.strategy import load_strategy_definition

pytestmark = pytest.mark.contract

AS_OF = datetime(2026, 4, 1, tzinfo=UTC)
ENTITY = "issuer:test"


def _fact(metric: str, value: str, *, fiscal_period: str | None = None, confidence: str = "0.9") -> Fact:
    return Fact(
        entity_id=ENTITY,
        metric=metric,
        value=Decimal(value),
        unit_family=METRICS[metric].unit_family,
        confidence=Decimal(confidence),
        as_of=AS_OF,
        fiscal_period=fiscal_period,
    )


def test_peg_company_guidance_computes_ratio_and_min_confidence() -> None:
    facts = [
        _fact("price", "100"),
        _fact("shares_outstanding", "1000000"),
        _fact("net_income", "5000000", fiscal_period=encode_annual(date(2025, 12, 31)), confidence="0.9"),
        _fact("company_guidance_growth", "25", confidence="0.54"),
    ]
    res = peg(
        facts,
        entity_id=ENTITY,
        growth_convention=GrowthConvention.COMPANY_GUIDANCE,
        as_of=AS_OF,
        cagr_years=3,
    )
    assert res.value == Decimal("0.8")
    assert res.confidence == Decimal("0.54")
    assert "growth_convention:company_guidance" in res.flags


def test_peg_company_guidance_refuses_when_unsourced() -> None:
    facts = [
        _fact("price", "100"),
        _fact("shares_outstanding", "1000000"),
        _fact("net_income", "5000000", fiscal_period=encode_annual(date(2025, 12, 31))),
    ]
    res = peg(
        facts,
        entity_id=ENTITY,
        growth_convention=GrowthConvention.COMPANY_GUIDANCE,
        as_of=AS_OF,
        cagr_years=3,
    )
    assert res.value is None
    assert "growth_convention_unsourced:company_guidance" in res.flags


def test_evaluate_cutoff_computes_and_ranks_peg_guidance() -> None:
    known = datetime(2026, 3, 1, tzinfo=UTC)

    def _rec(key: str, val: str, period: str | None = None) -> tuple[Any, Decimal]:
        kw: dict[str, Any] = {"subject": "issuer:a", "knowable_at": known}
        if period is not None:
            kw["period"] = period
        return measure_for_input_key(key, Decimal(val), **kw), Decimal("0.85")

    issuer = IssuerInput(
        issuer_id="issuer:a",
        records={
            "gross_profit": _rec("gross_profit", "500000000"),
            "total_assets": _rec("total_assets", "1000000000"),
            "headcount": _rec("headcount", "100"),
            "revenue": _rec("revenue", "800000000"),
            "shares_outstanding": _rec("shares_outstanding", "1000000"),
            "last_close": _rec("last_close", "100"),
            "net_income": _rec("net_income", "150000000", encode_annual(date(2025, 12, 31))),
            "company_guidance_growth": _rec("company_guidance_growth", "20"),
        },
        knowable_at={
            k: known
            for k in (
                "gross_profit",
                "total_assets",
                "headcount",
                "revenue",
                "shares_outstanding",
                "last_close",
                "net_income",
                "company_guidance_growth",
            )
        },
        periodic_records={
            "net_income": {
                encode_annual(date(2025, 12, 31)): _rec("net_income", "150000000", encode_annual(date(2025, 12, 31))),
            }
        },
        issuer_class=IssuerClass.NON_FINANCIAL,
    )
    decisions = evaluate_cutoff(
        [issuer],
        definition=load_strategy_definition("large_model_value_v0_definition_1_1_0.json"),
        cutoff_at=AS_OF,
        risk_free_rate=Decimal("0.04"),
        tree_pins=uniform_tree_pins(),
    )
    dec = decisions[0]
    assert dec.peg_guidance is not None and dec.peg_guidance > 0
    assert dec.peg_guidance_rank == 1
    assert dec.peg_guidance_confidence == Decimal("0.85")
