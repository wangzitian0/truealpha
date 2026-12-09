"""Focused tests for Yahoo split-unadjusted dividends and declarative trigger validation (#1996)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from data_engine.datahub.capture_core import market_price_adapter
from data_engine.datahub.capture_core.source_registrations import RouteCell, RouteContext
from data_engine.datahub.market_prices import (
    SPLIT_ADJUSTED,
    UNADJUSTED,
    PriceBarRecord,
    ingest_yahoo_daily_series,
    insert_market_prices_daily,
)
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
        def __enter__(self) -> _FakeCursor:
            return self

        def __exit__(self, *_a: object) -> None:
            pass

        def execute(self, sql: str, params: Any = None) -> None:
            executed.append((sql, params))

        def executemany(self, sql: str, rows: Any) -> None:
            executed.append((sql, list(rows)))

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


@pytest.mark.parametrize(
    "universe_id",
    ["universe:qqq-us-2026-09-30", "universe:topt-us-2026-03-31"],
)
def test_build_route_persists_yahoo_series_and_dividends_on_twelvedata_universes(
    monkeypatch: pytest.MonkeyPatch, universe_id: str
) -> None:
    calls: list[tuple[str, bytes, datetime]] = []

    class _FakeCursor:
        def cursor(self) -> _FakeCursor:
            return self

    fake_conn = _FakeCursor()
    quote = market_price_adapter.MarketPriceQuote(
        raw_bytes=NVDA_SAMPLE.read_bytes(),
        close=Decimal("126.57"),
        as_of=date(2024, 6, 28),
        knowable_at=datetime(2024, 6, 28, 20, 0, tzinfo=UTC),
    )
    monkeypatch.setattr(market_price_adapter, "yahoo_quote_fetcher", lambda _sym, _cutoff: quote)
    monkeypatch.setattr(
        "data_engine.datahub.market_prices.ingest_yahoo_daily_series",
        lambda _conn, symbol, raw_bytes, *, now: (
            calls.append((symbol, raw_bytes, now)) or {SPLIT_ADJUSTED: 0, UNADJUSTED: 0}
        ),
    )
    ctx = RouteContext(
        cutoff=datetime(2024, 7, 5, 22, 0, tzinfo=UTC),
        cutoff_date=date(2024, 7, 5),
        price_cutoff_date=date(2024, 7, 5),
        partition_start=datetime(2024, 7, 5, tzinfo=UTC),
        universe_published_at=None,
        coordinates={},
        connection=fake_conn,
        universe_id=universe_id,
    )
    cells = [RouteCell("wi-1", "market-price", "issuer:cik:1045810", "inst:1", "listing:xnas:nvda", "NVDA")]
    adapter = market_price_adapter.build_route(ctx, cells)
    result = adapter._fetcher("NVDA", date(2024, 7, 5))
    assert result is quote
    assert len(calls) == 1
    assert calls[0][0] == "NVDA"
    assert calls[0][2] == ctx.cutoff


def test_yahoo_insert_preserves_existing_twelvedata_bars() -> None:
    inserted: list[Any] = []

    class _FakeCursor:
        def __enter__(self) -> _FakeCursor:
            return self

        def __exit__(self, *_a: object) -> None:
            pass

        def execute(self, _sql: str, _params: Any = None) -> None:
            pass

        def executemany(self, _sql: str, rows: Any) -> None:
            inserted.extend(rows)

        def fetchall(self) -> list[Any]:
            return [
                (
                    "NVDA",
                    date(2024, 6, 28),
                    UNADJUSTED,
                    Decimal("124.00"),
                    Decimal("127.00"),
                    Decimal("123.00"),
                    Decimal("126.57"),
                    1000,
                    "twelvedata",
                )
            ]

    class _FakeConn:
        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

    td_existing = PriceBarRecord(
        symbol="NVDA",
        date=date(2024, 6, 28),
        open=Decimal("124.00"),
        high=Decimal("127.00"),
        low=Decimal("123.00"),
        close=Decimal("126.57"),
        volume=1000,
        source="yahoo",
    )
    yahoo_new = PriceBarRecord(
        symbol="NVDA",
        date=date(2024, 6, 27),
        open=Decimal("120.00"),
        high=Decimal("125.00"),
        low=Decimal("119.00"),
        close=Decimal("123.99"),
        volume=900,
        source="yahoo",
    )
    count = insert_market_prices_daily(_FakeConn(), [td_existing, yahoo_new], adjust=UNADJUSTED)  # type: ignore[arg-type]
    assert count == 1
    assert len(inserted) == 1
    assert inserted[0][1] == date(2024, 6, 27)
