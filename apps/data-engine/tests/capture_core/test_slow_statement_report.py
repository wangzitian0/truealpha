"""A tick statement that outlives `after_seconds` is reported with what the database says about it (#2138).

`qqq_live_pipeline` failed 4 of 8 times with `QueryCanceled` (statement_timeout 600 s) in the fund
consolidation query, which takes 76 ms on committed data. The exception carries no statement text and
no wait state, so the cause (a lock, io, cpu, a plan) is unknown. The report names the state of the
backend and of the sessions that block it, while the statement is still running.
"""

from __future__ import annotations

import time
from collections.abc import Iterator

import psycopg
import pytest
from data_engine.db_forensics import report_slow_statement
from truealpha_runtime.testing import isolated_test_database

pytestmark = pytest.mark.deps


@pytest.fixture
def database() -> Iterator[str]:
    with isolated_test_database("slowstmt") as url:
        yield url


def test_a_statement_that_runs_past_the_limit_is_reported_with_its_wait_state(database: str, monkeypatch) -> None:
    monkeypatch.setattr("data_engine.db_forensics.db.connect", lambda **_: psycopg.connect(database, autocommit=True))
    lines: list[str] = []
    with psycopg.connect(database) as connection:
        with report_slow_statement(
            connection, "fund consolidation", log=lines.append, after_seconds=0.5, check_seconds=0.2
        ):
            connection.execute("select pg_sleep(2)")
    assert len(lines) == 1, lines
    report = lines[0]
    assert "fund consolidation" in report
    assert "wait_event=PgSleep" in report
    assert "select pg_sleep(2)" in report
    assert "blocked_by=[]" in report
    assert "mart.entity_identity" in report


def test_a_fast_statement_is_not_reported_and_the_watcher_ends_at_once(database: str, monkeypatch) -> None:
    monkeypatch.setattr("data_engine.db_forensics.db.connect", lambda **_: psycopg.connect(database, autocommit=True))
    lines: list[str] = []
    started = time.monotonic()
    with psycopg.connect(database) as connection:
        with report_slow_statement(connection, "fast", log=lines.append, after_seconds=30.0):
            connection.execute("select 1")
    assert lines == []
    assert time.monotonic() - started < 5.0


def test_a_backend_that_waits_between_statements_is_not_reported(database: str, monkeypatch) -> None:
    monkeypatch.setattr("data_engine.db_forensics.db.connect", lambda **_: psycopg.connect(database, autocommit=True))
    lines: list[str] = []
    with psycopg.connect(database) as connection:
        with report_slow_statement(connection, "idle", log=lines.append, after_seconds=0.3, check_seconds=0.1):
            connection.execute("select 1")
            time.sleep(1.0)  # a tick waiting for a vendor: the transaction is open, no statement runs
    assert lines == []


def test_the_report_names_the_session_that_blocks_the_statement(database: str, monkeypatch) -> None:
    monkeypatch.setattr("data_engine.db_forensics.db.connect", lambda **_: psycopg.connect(database, autocommit=True))
    with psycopg.connect(database, autocommit=True) as admin:
        admin.execute("create table public.slowstmt_t (a int)")
    lines: list[str] = []
    with psycopg.connect(database) as holder, psycopg.connect(database, options="-c lock_timeout=1500") as waiter:
        holder.execute("lock table public.slowstmt_t in access exclusive mode")
        with report_slow_statement(waiter, "blocked", log=lines.append, after_seconds=0.5, check_seconds=0.2):
            with pytest.raises(psycopg.errors.LockNotAvailable):
                waiter.execute("lock table public.slowstmt_t in access share mode")
        holder_pid = holder.info.backend_pid
    assert len(lines) == 1, lines
    assert "wait_event_type=Lock" in lines[0]
    assert f"holder_pid={holder_pid}" in lines[0]
