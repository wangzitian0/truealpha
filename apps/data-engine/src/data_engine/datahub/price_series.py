"""Daily price series and split-event derivation."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import psycopg
from factors.backtest.corporate_actions import (
    DividendEvent,
    SeriesBar,
    SplitDerivationError,
    SplitEvent,
    derive_split_events,
)

from data_engine.datahub._helpers import has_table

DailySeries = dict[str, dict[date, tuple[Decimal | None, Decimal | None]]]

_LAST_CLOSE_BULK_SQL = (
    "select symbol, trading_date, close, transaction_time "
    "from staging.market_prices_daily "
    "where symbol = any(%s) and adjust = %s and close is not null "
    "order by symbol, trading_date asc, recorded_at desc"
)


class DailyCloseIndex:
    """In-memory PIT lookup equivalent to `trading_date < cutoff_date and transaction_time < cutoff_at`."""

    def __init__(
        self,
        dates_by_symbol: dict[str, list[date]],
        vintages_by_symbol: dict[str, list[list[tuple[Decimal, datetime]]]],
    ) -> None:
        self._dates = dates_by_symbol
        self._vintages = vintages_by_symbol

    @classmethod
    def from_rows(cls, rows: Sequence[tuple[str, date, Any, datetime]]) -> DailyCloseIndex:
        dates_by_symbol: dict[str, list[date]] = {}
        vintages_by_symbol: dict[str, list[list[tuple[Decimal, datetime]]]] = {}
        for symbol, trading_date, close, tx_time in rows:
            sym = str(symbol)
            dates = dates_by_symbol.setdefault(sym, [])
            vintages = vintages_by_symbol.setdefault(sym, [])
            if not dates or dates[-1] != trading_date:
                dates.append(trading_date)
                vintages.append([])
            vintages[-1].append((Decimal(close), tx_time))
        return cls(dates_by_symbol, vintages_by_symbol)

    def lookup(self, symbol: str, cutoff_at: datetime) -> tuple[Decimal, datetime] | None:
        dates = self._dates.get(symbol)
        if not dates:
            return None
        vintages = self._vintages[symbol]
        cutoff_date = cutoff_at.astimezone(UTC).date()
        idx = bisect_left(dates, cutoff_date) - 1
        for i in range(idx, -1, -1):
            for close, tx_time in vintages[i]:
                if tx_time < cutoff_at:
                    return close, tx_time
        return None


def load_daily_close_index(
    connection: psycopg.Connection[Any], symbols: Sequence[str], *, adjust: str
) -> DailyCloseIndex:
    if not symbols:
        return DailyCloseIndex({}, {})
    rows = connection.execute(_LAST_CLOSE_BULK_SQL, (sorted(set(symbols)), adjust)).fetchall()
    return DailyCloseIndex.from_rows(rows)


_SERIES_SQL = (
    "select distinct on (symbol, trading_date) symbol, trading_date, open, close "
    "from staging.market_prices_daily where symbol = any(%s) and adjust = %s "
    "order by symbol, trading_date, (source = 'twelvedata') desc, recorded_at desc"
)
_SERIES_BY_SOURCE_SQL = (
    "select distinct on (symbol, trading_date) symbol, trading_date, open, close "
    "from staging.market_prices_daily where symbol = any(%s) and adjust = %s and source = %s "
    "order by symbol, trading_date, recorded_at desc"
)


def load_daily_series(
    connection: psycopg.Connection[Any], symbols: Sequence[str], *, adjust: str, source: str | None = None
) -> DailySeries:
    series: DailySeries = {}
    rows = (
        connection.execute(_SERIES_SQL, (list(symbols), adjust)).fetchall()
        if source is None
        else connection.execute(_SERIES_BY_SOURCE_SQL, (list(symbols), adjust, source)).fetchall()
    )
    for symbol, trading_date, open_, close in rows:
        series.setdefault(symbol, {})[trading_date] = (open_, close)
    return series


def split_events_of(symbol: str, unadjusted: DailySeries, split_adjusted: DailySeries) -> tuple[SplitEvent, ...]:
    raw, adjusted = unadjusted.get(symbol, {}), split_adjusted.get(symbol, {})
    if raw and not adjusted:
        raise SplitDerivationError(f"{symbol}: unadjusted bars without split-adjusted bars; splits cannot be derived")
    return derive_split_events(
        symbol,
        [
            SeriesBar(
                session=day,
                unadjusted_open=raw.get(day, (None, None))[0],
                unadjusted_close=raw.get(day, (None, None))[1],
                split_adjusted_close=adjusted.get(day, (None, None))[1],
            )
            for day in sorted(set(raw) | set(adjusted))
        ],
    )


def split_events_by_symbol(
    symbols: Sequence[str], unadjusted: DailySeries, split_adjusted: DailySeries
) -> dict[str, tuple[SplitEvent, ...]]:
    events: dict[str, tuple[SplitEvent, ...]] = {}
    failures: list[str] = []
    for symbol in sorted(set(symbols)):
        try:
            events[symbol] = split_events_of(symbol, unadjusted, split_adjusted)
        except SplitDerivationError as error:
            failures.append(str(error))
    if failures:
        raise SplitDerivationError(f"{len(failures)} symbols have no derivable split events: " + "; ".join(failures))
    return events


def load_daily_dividends(
    connection: psycopg.Connection[Any], symbols: Sequence[str]
) -> dict[str, tuple[DividendEvent, ...]]:
    if not symbols or not has_table(connection, "staging.market_dividends_daily"):
        return {}
    rows = connection.execute(
        "select distinct on (symbol, ex_date) symbol, ex_date, amount_per_share, currency "
        "from staging.market_dividends_daily where symbol = any(%s) "
        "order by symbol, ex_date, recorded_at desc",
        (sorted(set(symbols)),),
    ).fetchall()
    grouped: dict[str, list[DividendEvent]] = {}
    for sym, ex_date_val, amt, curr in rows:
        dec = Decimal(str(amt))
        if dec > 0:
            grouped.setdefault(str(sym), []).append(
                DividendEvent(symbol=str(sym), ex_date=ex_date_val, amount_per_share=dec, currency=str(curr or "USD"))
            )
    return {sym: tuple(evs) for sym, evs in grouped.items()}


__all__ = [
    "DailyCloseIndex",
    "DailySeries",
    "load_daily_close_index",
    "load_daily_dividends",
    "load_daily_series",
    "split_events_by_symbol",
    "split_events_of",
]
