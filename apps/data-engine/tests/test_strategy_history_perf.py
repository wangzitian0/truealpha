"""Unit tests for #1959: strategy_history performance caches, PIT equivalence, and universe launch tags."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from data_engine.datahub.capture_core.sec_financial_adapter import IndexedFacts, build_bundle
from data_engine.datahub.price_series import DailyCloseIndex
from data_engine.datahub.standards import filing_extraction as fe
from data_engine.datahub.standards import listing_unit_ratio as lur
from data_engine.lanes.standards import history_run_config
from data_engine.run_launcher import UNIVERSE_TAG, launch_tags
from factors.snapshot_inputs import OperatingBranch


def test_cover_ratio_reader_reuses_http_and_caches_submissions_and_parsed_accessions(monkeypatch: Any) -> None:
    http_creations = 0
    submissions_fetches = 0
    archive_fetches = 0
    cover_parse_calls = 0

    class _FakeHttpCtx:
        def __enter__(self) -> object:
            return object()

        def __exit__(self, *_a: object) -> None:
            return None

    from data_engine.sources import sec

    def _fake_client() -> _FakeHttpCtx:
        nonlocal http_creations
        http_creations += 1
        return _FakeHttpCtx()

    monkeypatch.setattr(sec, "client", _fake_client)

    def _fake_fetch_bytes(_http: Any, _gw: Any, endpoint: str, _url: str, *, key: Any) -> bytes:
        nonlocal submissions_fetches, archive_fetches
        if endpoint == "submissions":
            submissions_fetches += 1
            return (
                b'{"filings":{"recent":{"form":["10-K","10-K"],"filingDate":["2025-02-15","2024-02-15"],'
                b'"accessionNumber":["0000100000-25-000002","0000100000-24-000001"],'
                b'"primaryDocument":["k25.htm","k24.htm"]},"files":[]}}'
            )
        archive_fetches += 1
        return b"<html><body>Common Stock $0.01 AKAM The Nasdaq Global Select Market</body></html>"

    monkeypatch.setattr(fe, "_fetch_bytes_via_gateway", _fake_fetch_bytes)

    orig_cover_securities = lur.cover_securities

    def _counting_cover_securities(body: bytes) -> tuple[Any, ...]:
        nonlocal cover_parse_calls
        cover_parse_calls += 1
        return orig_cover_securities(body)

    monkeypatch.setattr(lur, "cover_securities", _counting_cover_securities)

    cutoffs = [
        date(2024, 3, 31),
        date(2024, 6, 30),
        date(2024, 9, 30),
        date(2025, 3, 31),
        date(2025, 6, 30),
        date(2025, 9, 30),
    ]
    with lur.CoverRatioReader() as reader:
        results = [reader(100000, c, "AKAM") for c in cutoffs]

    assert len(results) == 6
    assert http_creations == 1
    assert submissions_fetches == 1
    # Only 2 unique annual accessions exist across all 6 cutoffs.
    assert archive_fetches == 2
    assert cover_parse_calls == 2


def test_indexed_facts_matches_raw_dict_build_bundle_bit_identically() -> None:
    payload: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "val": 1000,
                                "filed": "2024-02-10",
                                "start": "2023-01-01",
                                "end": "2023-12-31",
                                "accn": "0001-24-000001",
                                "form": "10-K",
                                "fy": 2023,
                                "fp": "FY",
                            },
                            {
                                "val": 1250,
                                "filed": "2025-02-12",
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "accn": "0001-25-000001",
                                "form": "10-K",
                                "fy": 2024,
                                "fp": "FY",
                            },
                        ]
                    }
                },
                "GrossProfit": {
                    "units": {
                        "USD": [
                            {
                                "val": 600,
                                "filed": "2024-02-10",
                                "start": "2023-01-01",
                                "end": "2023-12-31",
                                "accn": "0001-24-000001",
                                "form": "10-K",
                            },
                            {
                                "val": 780,
                                "filed": "2025-02-12",
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "accn": "0001-25-000001",
                                "form": "10-K",
                            },
                        ]
                    }
                },
                "Assets": {
                    "units": {
                        "USD": [
                            {
                                "val": 2000,
                                "filed": "2024-02-10",
                                "end": "2023-12-31",
                                "accn": "0001-24-000001",
                                "form": "10-K",
                            },
                            {
                                "val": 2400,
                                "filed": "2025-02-12",
                                "end": "2024-12-31",
                                "accn": "0001-25-000001",
                                "form": "10-K",
                            },
                        ]
                    }
                },
            },
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {
                                "val": 500,
                                "filed": "2024-02-10",
                                "end": "2024-01-31",
                                "accn": "0001-24-000001",
                                "form": "10-K",
                            },
                            {
                                "val": 300,
                                "filed": "2025-02-12",
                                "end": "2025-01-31",
                                "accn": "0001-25-000001",
                                "form": "10-K",
                                "segment": {"axis": "ClassA"},
                            },
                        ]
                    }
                }
            },
        }
    }
    indexed = IndexedFacts(payload)
    for cutoff in (date(2024, 3, 1), date(2025, 2, 11), date(2025, 3, 1)):
        raw_bundle = build_bundle(payload, cutoff, OperatingBranch.NON_FINANCIAL, raw_bytes=b"{}")
        idx_bundle = build_bundle(indexed, cutoff, OperatingBranch.NON_FINANCIAL, raw_bytes=b"{}")
        assert idx_bundle == raw_bundle


def test_daily_close_index_matches_sql_pit_semantics() -> None:
    t0 = datetime(2025, 1, 2, 21, 0, tzinfo=UTC)
    t1_old = datetime(2025, 1, 3, 21, 0, tzinfo=UTC)
    t1_future_restated = datetime(2025, 1, 10, 21, 0, tzinfo=UTC)
    t2 = datetime(2025, 1, 6, 21, 0, tzinfo=UTC)
    # Ordered by symbol, trading_date asc, recorded_at desc (newer revision first for 2025-01-03).
    index = DailyCloseIndex.from_rows(
        [
            ("AKAM", date(2025, 1, 2), Decimal("90.00"), t0),
            ("AKAM", date(2025, 1, 3), Decimal("91.50"), t1_future_restated),
            ("AKAM", date(2025, 1, 3), Decimal("91.00"), t1_old),
            ("AKAM", date(2025, 1, 6), Decimal("95.00"), t2),
        ]
    )
    # Same-day cutoff must not look ahead to trading_date == cutoff_date.
    assert index.lookup("AKAM", datetime(2025, 1, 6, 22, 0, tzinfo=UTC)) == (Decimal("91.00"), t1_old)
    # Cutoff after future restatement sees newer recorded_at revision for 2025-01-03.
    assert index.lookup("AKAM", datetime(2025, 1, 11, 0, 0, tzinfo=UTC)) == (Decimal("95.00"), t2)
    assert index.lookup("AKAM", datetime(2025, 1, 4, 0, 0, tzinfo=UTC)) == (Decimal("91.00"), t1_old)
    assert index.lookup("AKAM", datetime(2025, 1, 2, 23, 59, tzinfo=UTC)) is None


def test_standard_history_backfill_launch_tags_carry_universe_for_run_launcher() -> None:
    cfg = history_run_config("2026-11-30T09:07:00+00:00", "universe-list:sp500")
    tags = launch_tags("standard_history_backfill_pipeline", {}, cfg.to_config_dict(), instance=None)
    assert tags[UNIVERSE_TAG] == "universe-list:sp500"
