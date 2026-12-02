"""Focused tests for Yahoo split-unadjusted dividends and declarative trigger validation (#1996)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from data_engine.datahub.market_prices import SPLIT_ADJUSTED, UNADJUSTED, ingest_yahoo_daily_series
from data_engine.sources.yahoo import parse_yahoo_dividend_events
from truealpha_runtime.backtest_trigger import prepare_backtest_trigger

pytestmark = pytest.mark.contract

REPO_ROOT = Path(__file__).resolve().parents[4]
NVDA_SAMPLE = REPO_ROOT / "apps/data-engine/samples/events/NVDA_YAHOO_EVENTS_20240501_20240701.json"


def test_parse_yahoo_dividend_events_from_real_nvda_capture_and_presplit_unadjustment() -> None:
    payload = json.loads(NVDA_SAMPLE.read_text(encoding="utf-8"), parse_float=Decimal)
    now = datetime(2026, 4, 1, tzinfo=UTC)
    nvda_divs = parse_yahoo_dividend_events("NVDA", payload, now=now)
    assert len(nvda_divs) == 1
    assert nvda_divs[0].ex_date == date(2024, 6, 11)
    assert nvda_divs[0].amount_per_share == Decimal("0.010000")

    # Pre-split dividend: $0.004 post-split before 10:1 split on 2024-06-10 unadjusts to $0.040000.
    synthetic = {
        "chart": {
            "result": [
                {
                    "meta": {"currency": "USD"},
                    "events": {
                        "splits": {"1718026200": {"date": 1718026200, "numerator": 10.0, "denominator": 1.0}},
                        "dividends": {"1715002200": {"date": 1715002200, "amount": Decimal("0.004")}},
                    },
                }
            ]
        }
    }
    pre_divs = parse_yahoo_dividend_events("NVDA", synthetic, now=now)
    assert len(pre_divs) == 1
    assert pre_divs[0].ex_date == date(2024, 5, 6)
    assert pre_divs[0].amount_per_share == Decimal("0.040000")


def test_ingest_yahoo_daily_series_persists_dividends_with_backcompat_return() -> None:
    executed: list[tuple[str, Any]] = []

    class _FakeCursor:
        def __init__(self) -> None:
            self._row: Any = ("staging.market_dividends_daily",)

        def __enter__(self) -> _FakeCursor:
            return self

        def __exit__(self, *_a: object) -> None:
            pass

        def execute(self, sql: str, params: Any = None) -> None:
            executed.append((sql, params))
            if "to_regclass" in sql:
                self._row = ("staging.market_dividends_daily",)

        def executemany(self, sql: str, rows: Any) -> None:
            executed.append((sql, list(rows)))

        def fetchone(self) -> Any:
            return self._row

        def fetchall(self) -> list[Any]:
            return []

    class _FakeConn:
        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

        def transaction(self) -> _FakeCursor:
            return _FakeCursor()

    out = ingest_yahoo_daily_series(
        _FakeConn(),  # type: ignore[arg-type]
        "NVDA",
        NVDA_SAMPLE.read_bytes(),
        now=datetime(2024, 7, 5, 22, 0, tzinfo=UTC),
    )
    assert set(out) == {SPLIT_ADJUSTED, UNADJUSTED}
    assert any("insert into staging.market_dividends_daily" in sql for sql, _ in executed)


def test_prepare_backtest_trigger_accepts_declarative_panel_strategy() -> None:
    custom = {
        "strategy_kind": "declarative_panel_v1",
        "strategy_id": "panel_value_v1",
        "definition_version": "1.0.0",
        "universe": "qqq",
        "schedule": {
            "rule_id": "calendar_quarter_end_utc",
            "first_cutoff_at": "2026-03-31T23:59:59Z",
            "cutoff_inclusive": True,
        },
        "filters": [{"metric": "price_to_gross_profit", "op": "<=", "threshold": "15"}],
        "rank_metric": "gppe_uniform_charge_v0",
        "rank_direction": "desc",
        "selection_count": 5,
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
    prepared = prepare_backtest_trigger(custom_definition=custom, idempotency_key="dec-panel-1")
    assert prepared.exploratory is True
    assert prepared.custom_definition_sha256 is not None
    assert prepared.config["custom_definition"]["universe"] == "qqq"
