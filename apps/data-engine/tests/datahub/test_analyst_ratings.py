"""Gateway and Postgres integration tests for analyst ratings enrichment (#1791)."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from data_engine.datahub.analyst_ratings import (
    _consensus_confidence,
    compute_matured_track_record,
    compute_per_analyst_summaries,
    materialize_analyst_ratings,
    materialize_universe_analyst_ratings,
)
from data_engine.sources import moomoo as mm

pytestmark = pytest.mark.deps


class _StubMoomooRatingsContext:
    def __init__(self, *, summary_fails: bool) -> None:
        self._summary_fails = summary_fails

    def get_research_analyst_consensus(self, code: str) -> tuple[int, dict[str, Any]]:
        return mm.moomoo.RET_OK, {
            "rating": 4,
            "total": 10,
            "buy": 70,
            "hold": 20,
            "sell": 10,
            "target_high": 220,
            "target_low": 160,
            "target_mean": 195,
        }

    def get_research_rating_summary(self, code: str, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        if self._summary_fails:
            return mm.moomoo.RET_ERROR, {"error": "rating summary unavailable"}
        return mm.moomoo.RET_OK, {
            "analyst_rating_summary_list": [
                {
                    "analyst_info": {"analyst_id": "a-1", "success_rate": 80},
                    "rating_item_list": [{"recommendation_date_str": "2026-11-20", "rating": 5}],
                }
            ]
        }

    def get_valuation_detail(self, code: str, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        raise AssertionError(f"get_valuation_detail must not be called for {code}")


@pytest.mark.usefixtures("idle_moomoo_gate")
def test_failed_rating_summary_never_calls_valuation_detail_or_boosts_confidence(
    connection: psycopg.Connection[Any],
    call_ledger: Any,
) -> None:
    """Missing rating summary must not call `get_valuation_detail` or upgrade consensus confidence."""
    cutoff = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    issuer_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "https://truealpha.invalid/test/1791/fail"))
    run_id = "test-run-1791-no-valuation"

    capture = materialize_universe_analyst_ratings(
        connection,
        run_id=run_id,
        cutoff=cutoff,
        tickers={issuer_id: "MSFT"},
        ctx=_StubMoomooRatingsContext(summary_fails=True),
    )
    assert capture.rows == 1 and capture.failures == ()
    assert [row.endpoint for row in call_ledger] == ["get_research_analyst_consensus", "get_research_rating_summary"]

    stored = connection.execute(
        "select confidence, reason_codes from mart.issuer_analyst_ratings where run_id = %s and issuer_id = %s",
        (run_id, issuer_id),
    ).fetchone()
    assert stored is not None
    confidence, reason_codes = stored
    assert Decimal(str(confidence)) == _consensus_confidence(issuer_id)
    assert "vendor_timestamp" not in (reason_codes or [])


@pytest.mark.usefixtures("idle_moomoo_gate")
def test_nonempty_rating_summary_enriches_consensus_confidence(
    connection: psycopg.Connection[Any],
    call_ledger: Any,
) -> None:
    """Valid rating summary items still enrich consensus confidence and tag `vendor_timestamp`."""
    cutoff = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    issuer_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "https://truealpha.invalid/test/1791/ok"))
    run_id = "test-run-1791-with-summary"

    capture = materialize_universe_analyst_ratings(
        connection,
        run_id=run_id,
        cutoff=cutoff,
        tickers={issuer_id: "AAPL"},
        ctx=_StubMoomooRatingsContext(summary_fails=False),
    )
    assert capture.rows == 1 and capture.failures == ()
    assert [row.endpoint for row in call_ledger] == ["get_research_analyst_consensus", "get_research_rating_summary"]

    stored = connection.execute(
        "select consensus_rating, reason_codes from mart.issuer_analyst_ratings where run_id = %s and issuer_id = %s",
        (run_id, issuer_id),
    ).fetchone()
    assert stored is not None
    consensus_rating, reason_codes = stored
    assert Decimal(str(consensus_rating)) == Decimal("5")
    assert "vendor_timestamp" in (reason_codes or [])


def test_compute_matured_track_record_evaluates_past_calls_against_pit_closes() -> None:
    payload = {
        "analyst_rating_summary_list": [
            {
                "analyst_info": {"analyst_id": "a-1", "success_rate": 85},
                "rating_item_list": [
                    {"recommendation_date_str": "2026-01-05", "rating": 5},
                    {"recommendation_date_str": "2026-10-01", "rating": 5},  # unmatured as of 2026-11-24
                ],
            },
            {
                "analyst_info": {"analyst_id": "a-2", "success_rate": 60},
                "rating_item_list": [
                    {"recommendation_date_str": "2026-02-02", "rating": 2},
                ],
            },
        ]
    }
    closes = [
        (date(2026, 1, 5), Decimal("100")),
        (date(2026, 2, 2), Decimal("110")),
        (date(2026, 4, 3), Decimal("120")),  # +20% for a-1 buy -> hit (1)
        (date(2026, 5, 1), Decimal("125")),  # +13.6% for a-2 sell -> miss (0)
    ]
    score = compute_matured_track_record(
        payload,
        closes=closes,
        entity_id="issuer:cik:0000320193",
        as_of=datetime(2026, 11, 24, tzinfo=UTC),
    )
    assert score == Decimal("0.5")


def test_compute_per_analyst_summaries_and_materialize_analysts_json() -> None:
    payload = {
        "analyst_rating_summary_list": [
            {
                "analyst_info": {
                    "analyst_id": "a-1",
                    "analyst_name": "Alice Analyst",
                    "institution_name": "Alpha Securities",
                    "success_rate": 85,
                },
                "rating_item_list": [
                    {"recommendation_date_str": "2026-01-05", "rating": 5, "target_price": 150},
                    {"recommendation_date_str": "2026-10-01", "rating": 5, "target_price": 165},
                ],
            },
            {
                "analyst_info": {
                    "analyst_id": "a-2",
                    "analyst_name": "Bob Bear",
                    "institution_name": "Beta Research",
                    "success_rate": 60,
                },
                "rating_item_list": [
                    {"recommendation_date_str": "2026-02-02", "rating": 2, "target_price": 95},
                ],
            },
        ]
    }
    closes = [
        (date(2026, 1, 5), Decimal("100")),
        (date(2026, 2, 2), Decimal("110")),
        (date(2026, 4, 3), Decimal("120")),
        (date(2026, 5, 1), Decimal("125")),
    ]
    summaries = compute_per_analyst_summaries(
        payload,
        closes=closes,
        as_of=datetime(2026, 11, 24, tzinfo=UTC),
    )
    assert [s["analyst_id"] for s in summaries] == ["a-1", "a-2"]
    assert summaries[0]["institution"] == "Alpha Securities"
    assert summaries[0]["latest_rating"] == 5
    assert summaries[0]["latest_target_price"] == "165"
    assert summaries[0]["matured_calls"] == 1
    assert summaries[0]["hit_rate"] == "1.0000"
    assert summaries[1]["hit_rate"] == "0.0000"

    executed: list[tuple[str, Any]] = []

    class _FakeCur:
        def execute(self, sql: str, params: Any = None) -> None:
            executed.append((sql, params))

        def fetchone(self) -> tuple[bool]:
            return (True,)

        def __enter__(self) -> _FakeCur:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class _FakeConn:
        def cursor(self) -> _FakeCur:
            return _FakeCur()

        def execute(self, sql: str, params: Any = None) -> None:
            executed.append((sql, params))

    written = materialize_analyst_ratings(
        _FakeConn(),  # type: ignore[arg-type]
        run_id="capture-run:" + "c" * 64,
        cutoff=datetime(2026, 11, 24, tzinfo=UTC),
        ratings_data=[
            {
                "issuer_id": "33333333-3333-3333-3333-333333333333",
                "consensus_rating": Decimal("4"),
                "analysts_count": 2,
                "buy_count": 1,
                "hold_count": 0,
                "sell_count": 1,
                "analysts": summaries,
            }
        ],
    )
    assert written == 1
    insert_sql, insert_params = next(
        (sql, params) for sql, params in executed if "insert into mart.issuer_analyst_ratings" in sql
    )
    assert "analysts_json" in insert_sql
    assert insert_params[-1].obj == summaries


def test_unknown_stock_logs_warning_and_records_world_absence_without_failure(caplog: Any, monkeypatch: Any) -> None:
    """Delisted/unknown Moomoo symbols must log WARNING (not ERROR) and record MoomooSymbolNotFoundError (#2012)."""
    import logging

    from data_engine.datahub import analyst_ratings
    from data_engine.datahub.analyst_ratings import _ticker_row

    def _raise_unknown(*_args: Any, **_kwargs: Any) -> Any:
        raise mm.MoomooSymbolNotFoundError("get_research_analyst_consensus failed: Unknown stock. US.WBD")

    monkeypatch.setattr(analyst_ratings, "_research_payload", _raise_unknown)
    with caplog.at_level(logging.WARNING, logger="data_engine.datahub.analyst_ratings"):
        row, failure = _ticker_row(
            object(),
            ticker="WBD",
            company_id="issuer:wbd",
            as_of=datetime(2026, 12, 7, tzinfo=UTC),
            open_error=None,
            log_traceback=True,
        )
    assert failure is None
    assert isinstance(row, dict)
    assert row["reason_codes"] == ["fetch_error:MoomooSymbolNotFoundError"]
    assert any(r.levelno == logging.WARNING and "WBD" in r.message for r in caplog.records)
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)


def test_analyst_uid_fallback_and_nested_institution_extraction() -> None:
    """Use Moomoo `analyst_uid` over display name and parse nested `institution_info` (#2012)."""
    from data_engine.datahub.analyst_ratings import parse_rating_summary

    as_of = datetime(2026, 12, 8, tzinfo=UTC)
    payload = {
        "analyst_rating_summary_list": [
            {
                "analyst_info": {
                    "analyst_uid": "uid-1",
                    "analyst_name": "Jane Doe",
                    "institution_info": {"institution_name": "Nested Bank"},
                    "success_rate": 72,
                },
                "rating_item_list": [{"recommendation_date_str": "2026-01-05", "rating": 5, "target_price": 200}],
            },
            {
                "analyst_info": {"analyst_uid": "uid-2", "analyst_name": "John Smith", "success_rate": 65},
                "institution_info": {"org_name": "Top-Level Firm"},
                "rating_item_list": [{"recommendation_date_str": "2026-01-05", "rating": 4, "target_price": 180}],
            },
            {
                "analyst_info": {"analyst_uid": "uid-3", "analyst_name": "Solo Analyst", "success_rate": 50},
                "rating_item_list": [{"recommendation_date_str": "2026-01-05", "rating": 3}],
            },
        ]
    }
    parsed = parse_rating_summary(payload, as_of=as_of)
    assert [p.analyst_id for p in parsed] == ["uid-1", "uid-2", "uid-3"]

    closes = [(date(2026, 1, 5), Decimal("100")), (date(2026, 4, 3), Decimal("120"))]
    score = compute_matured_track_record(payload, closes=closes, entity_id="issuer:cik:0000320193", as_of=as_of)
    assert score is not None

    summaries = compute_per_analyst_summaries(payload, closes=closes, as_of=as_of)
    by_id = {s["analyst_id"]: s for s in summaries}
    assert by_id["uid-1"]["analyst_name"] == "Jane Doe"
    assert by_id["uid-1"]["institution"] == "Nested Bank"
    assert by_id["uid-2"]["institution"] == "Top-Level Firm"
    assert by_id["uid-3"]["institution"] is None
