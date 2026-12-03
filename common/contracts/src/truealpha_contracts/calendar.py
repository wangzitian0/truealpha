"""Algorithmic US Exchange Calendar SSOT (XNYS / NASDAQ) (#863, #1741)."""

from __future__ import annotations

import functools
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

NY_TZ = ZoneInfo("America/New_York")
MARKET_CLOSE_HOUR = 16
MARKET_EARLY_CLOSE_HOUR = 13
MAX_BAR_LAG_SESSIONS = 1


def easter_sunday(year: int) -> date:
    """Return Gregorian Easter Sunday for `year` using the Anonymous Gregorian algorithm."""
    a_val, b_val, c_val = year % 19, year // 100, year % 100
    d_val, e_val = b_val // 4, b_val % 4
    f_val = (b_val + 8) // 25
    g_val = (b_val - f_val + 1) // 3
    h_val = (19 * a_val + b_val - d_val - g_val + 15) % 30
    i_val, k_val = c_val // 4, c_val % 4
    l_val = (32 + 2 * e_val + 2 * i_val - h_val - k_val) % 7
    m_val = (a_val + 11 * h_val + 22 * l_val) // 451
    return date(year, (h_val + l_val - 7 * m_val + 114) // 31, ((h_val + l_val - 7 * m_val + 114) % 31) + 1)


def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    first = 1 + (weekday - date(year, month, 1).weekday()) % 7
    return date(year, month, first + 7 * (nth - 1))


def _observed_holiday(day: date, *, observe_saturday: bool = True) -> date | None:
    if day.weekday() == 5:
        return day - timedelta(days=1) if observe_saturday else None
    return day + timedelta(days=1) if day.weekday() == 6 else day


@functools.lru_cache(maxsize=64)
def xnys_holidays(year: int) -> frozenset[date]:
    """Return full-day XNYS/NYSE market closures for `year`."""
    last_may = date(year, 5, 31)
    candidates: list[date | None] = [
        _observed_holiday(date(year, 1, 1), observe_saturday=False),
        _nth_weekday(year, 1, 0, 3),  # MLK Jr. Day
        _nth_weekday(year, 2, 0, 3),  # Presidents' Day
        easter_sunday(year) - timedelta(days=2),  # Good Friday
        last_may - timedelta(days=last_may.weekday()),  # Memorial Day
        _observed_holiday(date(year, 6, 19)) if year >= 2022 else None,  # Juneteenth (NYSE closed starting 2022)
        _observed_holiday(date(year, 7, 4)),  # Independence Day
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving Day
        _observed_holiday(date(year, 12, 25)),  # Christmas Day
        date(2025, 1, 9) if year == 2025 else None,  # National Day of Mourning for Jimmy Carter
    ]
    return frozenset(day for day in candidates if day is not None)


@functools.lru_cache(maxsize=64)
def xnys_early_close_days(year: int) -> frozenset[date]:
    """Return 13:00 ET early-close XNYS trading days for `year`."""
    early_closes = {_nth_weekday(year, 11, 3, 4) + timedelta(days=1)}
    if is_xnys_trading_day(xmas_eve := date(year, 12, 24)):
        early_closes.add(xmas_eve)
    if date(year, 7, 4).weekday() in (1, 2, 3, 4) and is_xnys_trading_day(date(year, 7, 3)):
        early_closes.add(date(year, 7, 3))
    return frozenset(early_closes)


def is_xnys_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in xnys_holidays(day.year)


is_market_session = is_xnys_trading_day


def xnys_session_close_utc(trading_date: date) -> datetime:
    """Return regular (16:00 ET) or early-close (13:00 ET) market close instant in UTC."""
    hour = MARKET_EARLY_CLOSE_HOUR if trading_date in xnys_early_close_days(trading_date.year) else MARKET_CLOSE_HOUR
    return datetime(trading_date.year, trading_date.month, trading_date.day, hour, 0, tzinfo=NY_TZ).astimezone(UTC)


def previous_market_session(day: date, *, strictly_before: bool = False) -> date:
    candidate = day - timedelta(days=1) if strictly_before else day
    while not is_xnys_trading_day(candidate):
        candidate -= timedelta(days=1)
    return candidate


def most_recent_xnys_session(day: date) -> date:
    return previous_market_session(day, strictly_before=False)


def oldest_session_within_lag(latest: date, max_lag_sessions: int = MAX_BAR_LAG_SESSIONS) -> date:
    oldest = latest
    for _ in range(max_lag_sessions):
        oldest = previous_market_session(oldest, strictly_before=True)
    return oldest


def settled_session_for_cutoff(cutoff: datetime) -> date:
    """Return the latest XNYS session whose market close (13:00 or 16:00 ET) is <= `cutoff`."""
    local_day = cutoff.astimezone(NY_TZ).date()
    if is_xnys_trading_day(local_day) and cutoff.astimezone(UTC) >= xnys_session_close_utc(local_day):
        return local_day
    return previous_market_session(local_day, strictly_before=True)
