"""Tests for U.S. Treasury static archive URLs and CSV parsing (#1986)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from data_engine.datahub import treasury_rates
from data_engine.datahub.treasury_rates import (
    BASE_URL,
    TreasuryFormatError,
    TreasuryRefreshError,
    YearResult,
    fetch_key_of,
    parse_par_yield_csv,
    refresh_macro_series,
    year_url,
)

pytestmark = pytest.mark.contract

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "treasury"


def test_year_url_and_fetch_key_use_static_s3_archives() -> None:
    assert year_url(2026) == f"{BASE_URL}/par-yield-curve-rates-2026.csv"
    assert year_url(2024) == f"{BASE_URL}/par-yield-curve-rates-2024.csv"
    assert year_url(2023) == f"{BASE_URL}/par-yield-curve-rates-1990-2023.csv"
    assert year_url(2000) == f"{BASE_URL}/par-yield-curve-rates-1990-2023.csv"

    day = date(2026, 12, 2)
    key_2023 = fetch_key_of(2023, on=day)
    key_2020 = fetch_key_of(2020, on=day)
    key_2026 = fetch_key_of(2026, on=day)
    assert key_2023 == key_2020
    assert key_2023.canonical_entity_id == "archive:1990-2023"
    assert key_2026.canonical_entity_id == "year:2026"


def test_parse_par_yield_csv_single_year_2026() -> None:
    body = (FIXTURES / "daily_treasury_yield_curve_2026.sample.csv").read_bytes()
    parsed = parse_par_yield_csv(body, year=2026)
    bill_3m = parsed["us_treasury_bill_3_month"]
    note_2y = parsed["us_treasury_note_2_year"]
    note_10y = parsed["us_treasury_note_10_year"]
    assert bill_3m[-1].observation_date == date(2026, 10, 13)
    assert bill_3m[-1].value == Decimal("0.0426")
    assert note_2y[-1].value == Decimal("0.0479")
    assert note_10y[-1].value == Decimal("0.0521")


def test_parse_par_yield_csv_rejects_out_of_year_for_recent_files() -> None:
    body = (FIXTURES / "daily_treasury_yield_curve_2023.sample.csv").read_bytes()
    with pytest.raises(TreasuryFormatError, match="outside 2026"):
        parse_par_yield_csv(body, year=2026)


def test_parse_par_yield_csv_multi_year_archive_filters_and_accepts_lowercase_headers() -> None:
    archive_body = (
        b"date,1 mo,2 mo,3 mo,4 mo,6 mo,1 yr,2 yr,3 yr,5 yr,7 yr,10 yr,20 yr,30 yr\n"
        b"01/02/1990,,,7.83,,7.89,7.81,7.87,7.9,7.87,7.98,7.94,,8.0\n"
        b"12/29/2023,5.6,5.59,5.4,5.41,5.26,4.79,4.23,4.01,3.84,3.88,3.88,4.2,4.03\n"
        b"12/28/2023,5.57,5.55,5.45,5.42,5.28,4.82,4.26,4.02,3.83,3.84,3.84,4.14,3.98\n"
    )
    parsed = parse_par_yield_csv(archive_body, year=2023)
    assert [o.observation_date for o in parsed["us_treasury_bill_3_month"]] == [
        date(2023, 12, 28),
        date(2023, 12, 29),
    ]
    assert parsed["us_treasury_bill_3_month"][-1].value == Decimal("0.054")
    assert parsed["us_treasury_note_10_year"][-1].value == Decimal("0.0388")

    with pytest.raises(TreasuryFormatError, match="contains no rows for 2022"):
        parse_par_yield_csv(archive_body, year=2022)


def test_refresh_macro_series_fetches_historical_bundle_once_across_years(monkeypatch: pytest.MonkeyPatch) -> None:
    archive_body = (
        b"date,1 mo,2 mo,3 mo,4 mo,6 mo,1 yr,2 yr,3 yr,5 yr,7 yr,10 yr,20 yr,30 yr\n"
        b"12/30/2022,4.12,4.36,4.42,4.69,4.76,4.73,4.41,4.22,3.99,3.96,3.88,4.14,3.97\n"
        b"12/29/2023,5.6,5.59,5.4,5.41,5.26,4.79,4.23,4.01,3.84,3.88,3.88,4.2,4.03\n"
    )
    fetched_years: list[int] = []
    inserted_fetches: list[str] = []
    persisted_years: list[int] = []

    def fake_fetch(year: int, _key: object) -> bytes:
        fetched_years.append(year)
        return archive_body

    def fake_insert_fetch(_conn: object, **kwargs: object) -> int:
        inserted_fetches.append(str(kwargs["source_record_id"]))
        return 77

    def fake_persist(_conn: object, obs: dict[str, object], *, year: int, fetch_id: int, fetched_at: datetime) -> int:
        assert fetch_id == 77
        persisted_years.append(year)
        return sum(len(v) for v in obs.values())  # type: ignore[arg-type]

    monkeypatch.setattr(treasury_rates, "register_series", lambda *_a, **_kw: None)
    monkeypatch.setattr(treasury_rates, "years_to_fetch", lambda *_a, **_kw: [2023, 2022])
    monkeypatch.setattr(treasury_rates, "has_landed", lambda *_a, **_kw: False)
    monkeypatch.setattr(treasury_rates.raw_store, "insert_fetch", fake_insert_fetch)
    monkeypatch.setattr(treasury_rates, "persist_observations", fake_persist)

    conn = MagicMock()
    results = refresh_macro_series(
        conn,
        today=date(2026, 12, 2),
        fetch=fake_fetch,
        clock=lambda: datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
    )

    assert fetched_years == [2023]
    assert len(inserted_fetches) == 1
    assert persisted_years == [2023, 2022]
    assert [r.year for r in results] == [2023, 2022]
    assert [r.inserted for r in results] == [3, 3]


@pytest.mark.parametrize(
    ("today", "failing_year", "status", "fails"),
    [
        (date(2027, 1, 1), 2027, 404, False),
        (date(2027, 1, 7), 2027, 404, False),
        (date(2027, 1, 8), 2027, 404, True),
        (date(2027, 1, 2), 2026, 404, True),
        (date(2027, 1, 2), 2027, 500, True),
    ],
    ids=["first-day", "last-day", "overdue", "earlier-year", "server-error"],
)
def test_only_a_missing_file_of_the_new_year_is_expected(
    monkeypatch: pytest.MonkeyPatch, today: date, failing_year: int, status: int, fails: bool
) -> None:
    """The Treasury has no file for a year before its first business day (#2195)."""

    def fake_refresh(_conn: object, year: int, **_kw: object) -> tuple[YearResult, None]:
        if year == failing_year:
            treasury_rates.fetch_year(year, MagicMock())
        return YearResult(year=year, inserted=0, fetch_id=None, observations=0), None

    monkeypatch.setattr(treasury_rates, "register_series", lambda *_a, **_kw: None)
    monkeypatch.setattr(treasury_rates, "years_to_fetch", lambda *_a, **_kw: [2027, 2026])
    monkeypatch.setattr(treasury_rates, "_refresh_year", fake_refresh)
    monkeypatch.setattr(treasury_rates, "create_http_client", MagicMock())
    monkeypatch.setattr(
        treasury_rates.gateway, "http_get", lambda *_a, **_kw: MagicMock(status_code=status, content=b"")
    )

    if fails:
        with pytest.raises(TreasuryRefreshError, match=f"{failing_year}: Treasury"):
            refresh_macro_series(MagicMock(), today=today)
    else:
        assert [r.year for r in refresh_macro_series(MagicMock(), today=today)] == [2026]
