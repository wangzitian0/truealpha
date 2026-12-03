"""Counterfactual US XNYS calendar contract tests (CF-5, #863, #1741)."""

from __future__ import annotations

from datetime import date, datetime

import pytest
from truealpha_contracts.calendar import (
    NY_TZ,
    is_market_session,
    is_xnys_trading_day,
    oldest_session_within_lag,
    previous_market_session,
    settled_session_for_cutoff,
    xnys_early_close_days,
    xnys_holidays,
    xnys_session_close_utc,
)

pytestmark = pytest.mark.contract


def test_weekends_and_algorithmic_holidays_including_2025_carter_and_post_2027() -> None:
    assert not is_market_session(date(2026, 11, 21))
    assert not is_market_session(date(2026, 11, 22))
    # 2025-01-09 Jimmy Carter National Day of Mourning
    assert date(2025, 1, 9) in xnys_holidays(2025)
    assert not is_xnys_trading_day(date(2025, 1, 9))
    assert previous_market_session(date(2025, 1, 9), strictly_before=False) == date(2025, 1, 8)
    # Juneteenth observed starting 2022 only
    assert is_xnys_trading_day(date(2021, 6, 18))
    assert date(2022, 6, 20) in xnys_holidays(2022)
    # 2026 Thanksgiving & Christmas + post-2027 algorithmic Good Friday (2029-03-30)
    assert date(2026, 11, 26) in xnys_holidays(2026)
    assert date(2026, 12, 25) in xnys_holidays(2026)
    assert date(2029, 3, 30) in xnys_holidays(2029)
    assert not is_xnys_trading_day(date(2029, 3, 30))


def test_early_closes_settle_at_1300_et() -> None:
    # Black Friday 2026-11-27 closes at 13:00 ET
    assert is_market_session(date(2026, 11, 27))
    assert date(2026, 11, 27) in xnys_early_close_days(2026)
    assert xnys_session_close_utc(date(2026, 11, 27)).astimezone(NY_TZ).hour == 13
    assert settled_session_for_cutoff(datetime(2026, 11, 27, 12, 59, tzinfo=NY_TZ)) == date(2026, 11, 25)
    assert settled_session_for_cutoff(datetime(2026, 11, 27, 13, 0, tzinfo=NY_TZ)) == date(2026, 11, 27)
    assert settled_session_for_cutoff(datetime(2026, 11, 27, 17, 0, tzinfo=NY_TZ)) == date(2026, 11, 27)

    # 2025-07-03 (Jul 4 is Friday) & 2026-12-24 close at 13:00 ET
    assert date(2025, 7, 3) in xnys_early_close_days(2025)
    assert date(2026, 12, 24) in xnys_early_close_days(2026)
    assert settled_session_for_cutoff(datetime(2025, 7, 3, 13, 0, tzinfo=NY_TZ)) == date(2025, 7, 3)


def test_previous_and_settled_sessions_across_holidays() -> None:
    assert previous_market_session(date(2026, 11, 26), strictly_before=False) == date(2026, 11, 25)
    assert previous_market_session(date(2026, 11, 26), strictly_before=True) == date(2026, 11, 25)
    assert previous_market_session(date(2026, 11, 27), strictly_before=True) == date(2026, 11, 25)
    assert oldest_session_within_lag(date(2026, 11, 27)) == date(2026, 11, 25)
    assert settled_session_for_cutoff(datetime(2026, 11, 26, 21, 0, tzinfo=NY_TZ)) == date(2026, 11, 25)
    assert settled_session_for_cutoff(datetime(2026, 11, 30, 9, 0, tzinfo=NY_TZ)) == date(2026, 11, 27)
