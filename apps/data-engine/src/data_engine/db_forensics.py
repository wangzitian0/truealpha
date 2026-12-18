"""Report what the database says about a statement that runs long (#2138).

A tick runs in one transaction on one connection. When one of its statements hits `statement_timeout`
(600 s in `data_engine.db.connect`), psycopg raises `QueryCanceled` with no statement text and no wait
state, so the cause (a lock, io, cpu, a plan) cannot be read afterwards. The watcher reads
`pg_stat_activity` and `pg_locks` through a second connection while the statement is still running.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import psycopg

from data_engine import db

logger = logging.getLogger(__name__)

_MART_RELATIONS = (
    "mart.entity_identity",
    "mart.fund_holdings",
    "mart.fund_holdings_resolved",
    "mart.fund_holdings_coverage",
    "mart.fund_holdings_valuation",
    "mart.metric_node_values",
    "mart.strategy_decisions",
)

_SELF_SQL = """
select state, wait_event_type, wait_event, now() - xact_start, now() - query_start,
       pg_blocking_pids(pid), left(query, 160)
from pg_stat_activity where pid = %s
"""
_BLOCKER_SQL = """
select pid, state, wait_event_type, wait_event, now() - xact_start, left(query, 120)
from pg_stat_activity where pid = any(%s)
"""
_RELATION_SQL = """
select schemaname || '.' || relname, n_live_tup, n_dead_tup, pg_relation_size(relid),
       last_autovacuum, last_autoanalyze
from pg_stat_all_tables where schemaname || '.' || relname = any(%s) order by 1
"""


def _read(connection: Any, pid: int) -> tuple[Any, ...] | None:
    return connection.execute(_SELF_SQL, (pid,)).fetchone()


def _describe(connection: Any, pid: int, row: tuple[Any, ...]) -> str:
    state, wait_type, wait_event, xact_age, query_age, blockers, query = row
    parts = [
        f"pid={pid} state={state} wait_event_type={wait_type} wait_event={wait_event}",
        f"xact_age={xact_age} query_age={query_age} blocked_by={list(blockers)}",
        f"query={query!r}",
    ]
    for holder in connection.execute(_BLOCKER_SQL, (list(blockers),)).fetchall() if blockers else ():
        parts.append(
            f"holder_pid={holder[0]} state={holder[1]} wait_event_type={holder[2]} wait_event={holder[3]} "
            f"xact_age={holder[4]} query={holder[5]!r}"
        )
    for rel in connection.execute(_RELATION_SQL, (list(_MART_RELATIONS),)).fetchall():
        parts.append(f"relation {rel[0]}: live={rel[1]} dead={rel[2]} bytes={rel[3]} vacuum={rel[4]} analyze={rel[5]}")
    return "; ".join(parts)


@contextmanager
def report_slow_statement(
    connection: Any,
    label: str,
    *,
    log: Callable[[str], None] = logger.warning,
    after_seconds: float = 30.0,
    every_seconds: float = 120.0,
    check_seconds: float = 15.0,
) -> Iterator[None]:
    """While the body runs on `connection`, log the backend once a statement has been active for `after_seconds`.

    The watcher reads `pg_stat_activity` through a second connection every `check_seconds`. A backend that is idle
    (the tick waits for a vendor) is not reported. The same statement is reported again after `every_seconds`.
    """
    pid = connection.info.backend_pid
    stop = threading.Event()

    def watch() -> None:
        reported_at: dict[Any, float] = {}
        try:
            with db.connect(autocommit=True) as watcher:
                while not stop.wait(check_seconds):
                    row = _read(watcher, pid)
                    if row is None or row[0] != "active" or row[4].total_seconds() < after_seconds:
                        continue
                    key = row[6]
                    now = time.monotonic()
                    if key in reported_at and now - reported_at[key] < every_seconds:
                        continue
                    reported_at[key] = now
                    log(f"slow statement ({label}): {_describe(watcher, pid, row)}")
        except psycopg.Error as exc:  # the report must never fail the tick
            log(f"slow statement ({label}): the report could not be read: {type(exc).__name__}")

    thread = threading.Thread(target=watch, name=f"slow-statement-{label}", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=5.0)
