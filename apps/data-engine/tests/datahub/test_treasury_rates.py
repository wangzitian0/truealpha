"""Tests for U.S. Treasury static archive URLs and CSV parsing (#1986)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from data_engine.datahub.treasury_rates import (
    BASE_URL,
    TreasuryFormatError,
    parse_par_yield_csv,
    year_url,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "treasury"


def test_year_url_uses_static_s3_archives() -> None:
    assert year_url(2026) == f"{BASE_URL}/par-yield-curve-rates-2026.csv"
    assert year_url(2024) == f"{BASE_URL}/par-yield-curve-rates-2024.csv"
    assert year_url(2023) == f"{BASE_URL}/par-yield-curve-rates-1990-2023.csv"
    assert year_url(2000) == f"{BASE_URL}/par-yield-curve-rates-1990-2023.csv"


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
