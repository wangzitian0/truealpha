"""#2158: the weekly standard history visits only the cutoffs whose inputs the last good run did not see."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from data_engine import raw_store
from data_engine.datahub.standards import history
from data_engine.datahub.standards.backfill import BackfillReport
from data_engine.datahub.standards.planner import UniverseIssuer
from truealpha_contracts.models import DataSource
from truealpha_runtime.testing import InMemoryRawObjectStore, isolated_test_database

pytestmark = pytest.mark.deps

STANDARD = "employees_total"
UNIVERSE = "universe-list:qqq"
TICK = datetime(2026, 12, 21, 9, 7, tzinfo=UTC)
ISSUERS = [
    UniverseIssuer(issuer_id="issuer:cik:0000320193", ticker="AAPL", listing_id="listing:xnas:aapl", cik=320193),
    UniverseIssuer(issuer_id="issuer:cik:0000789019", ticker="MSFT", listing_id="listing:xnas:msft", cik=789019),
]


@pytest.fixture
def database_url() -> Iterator[str]:
    """A private migrated database: the history run commits, so it must not share the test transaction."""
    with isolated_test_database("history") as url:
        yield str(url)


@pytest.fixture
def db(database_url: str) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(database_url) as connection:
        yield connection


class _Scans:
    """Stands in for the per-cutoff backfill: records the visited cutoffs and reports one replayed cell each."""

    def __init__(self, transient_at: datetime | None = None) -> None:
        self.cutoffs: list[datetime] = []
        self.transient_at = transient_at

    def __call__(self, _connection: Any, *, universe: str, standard_name: str, cutoff: datetime, **_: Any) -> Any:
        self.cutoffs.append(cutoff)
        report = BackfillReport(universe=universe, standard=standard_name, mode="backfill", cutoff=cutoff)
        status = "deferred_capacity" if cutoff == self.transient_at else "already_recorded"
        report.cells.append({"status": status, "model_replayed": True, "fact_id": None})
        return report


@pytest.fixture
def scans(monkeypatch: pytest.MonkeyPatch) -> _Scans:
    recorder = _Scans()
    monkeypatch.setattr(history, "run_standard_backfill", recorder)
    monkeypatch.setattr(history, "resolve_issuers", lambda *_a, **_k: list(ISSUERS))
    return recorder


def _run(connection: Any, *, tick: datetime = TICK, months: int = 36, full: bool = False) -> history.HistoryReport:
    return history.run_standard_history(
        connection,
        universe=UNIVERSE,
        standard_name=STANDARD,
        tick=tick,
        months=months,
        gateway=object(),  # type: ignore[arg-type]
        log=lambda _line: None,
        full=full,
    )


def _record_filing(
    connection: Any, *, cik: int, published: str, form: str = "10-K", recorded_at: str | None = None
) -> None:
    """A filing that another writer inserts and commits; `recorded_at` is whatever that writer says."""
    connection.execute(
        "insert into raw.fetches (source, source_record_id, payload_sha256, object_uri, content_type, byte_length,"
        " source_published_at, fetched_at, recorded_at, metadata) values ('sec', %s, %s, 's3://truealpha-raw/x',"
        " 'text/html', 1, %s, '2020-01-01T00:00:00+00:00', coalesce(%s::timestamptz, clock_timestamp()), %s::jsonb)",
        (
            f"filing-document:CIK{cik:010d}:0001",
            hashlib.sha256(f"{cik}-{published}-{form}".encode()).hexdigest(),
            published,
            recorded_at,
            json.dumps({"form": form}),
        ),
    )
    connection.commit()


def test_an_unchanged_universe_visits_no_cutoff_and_replays_no_cell(db: Any, scans: _Scans) -> None:
    first = _run(db)
    assert len(scans.cutoffs) == 36 and first.counts()["replays"] == 36
    assert "no watermark" in first.scope

    scans.cutoffs.clear()
    second = _run(db)
    assert scans.cutoffs == []
    counts = second.counts()
    assert counts["replays"] == 0 and counts["cutoffs_visited"] == 0 and counts["cutoffs_skipped"] == 36
    assert second.scope.startswith("incremental: 0 of 36")


def test_a_new_annual_filing_reopens_only_the_cutoffs_at_or_after_its_publication(db: Any, scans: _Scans) -> None:
    _run(db)
    scans.cutoffs.clear()
    _record_filing(db, cik=320193, published="2025-06-10T00:00:00+00:00")
    _run(db)
    assert scans.cutoffs[0] == datetime(2025, 6, 30, 23, 59, 59, tzinfo=UTC)
    assert scans.cutoffs[-1] == datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC) and len(scans.cutoffs) == 18

    scans.cutoffs.clear()
    _run(db)
    assert scans.cutoffs == []


def test_inputs_that_cannot_open_a_cell_do_not_reopen_a_cutoff(db: Any, scans: _Scans) -> None:
    _run(db)
    scans.cutoffs.clear()
    _record_filing(db, cik=320193, published="2025-06-10T00:00:00+00:00", form="10-Q")
    _record_filing(db, cik=1018724, published="2025-06-10T00:00:00+00:00")
    _run(db)
    assert scans.cutoffs == []


def test_a_new_month_end_is_visited_and_the_window_slides(db: Any, scans: _Scans) -> None:
    _run(db)
    scans.cutoffs.clear()
    _run(db, tick=datetime(2027, 1, 4, 9, 7, tzinfo=UTC))
    assert scans.cutoffs == [datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)]


def test_a_cutoff_with_a_capacity_refusal_is_retried_and_only_that_one(db: Any, scans: _Scans) -> None:
    refused = datetime(2025, 3, 31, 23, 59, 59, tzinfo=UTC)
    scans.transient_at = refused
    _run(db)
    scans.cutoffs.clear()
    scans.transient_at = None
    _run(db)
    assert scans.cutoffs == [refused]
    scans.cutoffs.clear()
    _run(db)
    assert scans.cutoffs == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda c, _m: {"full": True}, "requested"),
        (lambda c, _m: {"months": 24}, "months changed"),
        (
            lambda c, monkeypatch: monkeypatch.setattr(history, "resolve_issuers", lambda *_a, **_k: ISSUERS[:1]),
            "universe changed",
        ),
    ],
)
def test_anything_that_makes_the_old_answer_untrustworthy_rebuilds_every_cutoff(
    db: Any, scans: _Scans, monkeypatch: pytest.MonkeyPatch, change: Callable[..., Any], reason: str
) -> None:
    _run(db)
    scans.cutoffs.clear()
    options = change(db, monkeypatch) or {}
    report = _run(db, **options)
    assert len(scans.cutoffs) == (24 if "months" in options else 36)
    assert report.scope == f"full: {reason}"


def test_a_row_with_a_backdated_recorded_at_is_still_a_new_input(db: Any, scans: _Scans) -> None:
    """`insert_fetch` takes recorded_at from its caller, so the column is not a clock."""
    _run(db)
    scans.cutoffs.clear()
    _record_filing(db, cik=320193, published="2026-05-10T00:00:00+00:00", recorded_at="2020-01-01T00:00:00+00:00")
    _run(db)
    assert scans.cutoffs[0] == datetime(2026, 5, 31, 23, 59, 59, tzinfo=UTC) and len(scans.cutoffs) == 7


def test_a_transaction_that_is_open_during_the_run_and_commits_after_it_is_not_missed(
    database_url: str, db: Any, scans: _Scans
) -> None:
    """The row is inserted before the run starts, committed after it ends: a clock point cannot see it."""
    with psycopg.connect(database_url) as other:
        other.execute(
            "insert into raw.fetches (source, source_record_id, payload_sha256, object_uri, content_type, byte_length,"
            " source_published_at, fetched_at, metadata) values ('sec', 'filing-document:CIK0000320193:0002', %s,"
            " 's3://truealpha-raw/y', 'text/html', 1, '2026-09-10T00:00:00+00:00', '2020-01-01T00:00:00+00:00',"
            ' \'{"form": "10-K"}\'::jsonb)',
            ("a" * 64,),
        )
        _run(db)
        other.commit()
    scans.cutoffs.clear()
    _run(db)
    assert scans.cutoffs[0] == datetime(2026, 9, 30, 23, 59, 59, tzinfo=UTC) and len(scans.cutoffs) == 3


def test_the_rows_a_run_inserts_itself_are_ignored_by_identity_and_everyone_elses_are_not(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = InMemoryRawObjectStore()
    visited: list[datetime] = []

    def scan(connection: Any, *, universe: str, standard_name: str, cutoff: datetime, **_: Any) -> Any:
        visited.append(cutoff)
        if len(visited) == 1:  # the run fetches an old filing, as the extraction does
            raw_store.insert_fetch(
                connection,
                source=DataSource.SEC,
                source_record_id="filing-document:CIK0000320193:0003",
                body=b"<html>10-K</html>",
                content_type="text/html",
                fetched_at=datetime(2026, 12, 1, tzinfo=UTC),
                source_published_at=datetime(2023, 2, 14, tzinfo=UTC),
                metadata={"form": "10-K"},
                store=store,
            )
        report = BackfillReport(universe=universe, standard=standard_name, mode="backfill", cutoff=cutoff)
        report.cells.append({"status": "already_recorded", "model_replayed": True, "fact_id": None})
        return report

    monkeypatch.setattr(history, "run_standard_backfill", scan)
    monkeypatch.setattr(history, "resolve_issuers", lambda *_a, **_k: list(ISSUERS))
    _run(db)
    visited.clear()
    _run(db)
    assert visited == []

    _record_filing(db, cik=789019, published="2024-03-05T00:00:00+00:00")
    _run(db)
    assert visited[0] == datetime(2024, 3, 31, 23, 59, 59, tzinfo=UTC)


def test_a_different_extraction_version_or_transaction_epoch_rebuilds_every_cutoff(
    db: Any, scans: _Scans, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(db)
    scans.cutoffs.clear()
    monkeypatch.setattr(history, "extraction_version", lambda: "another prompt")
    assert _run(db).scope == "full: extraction version changed" and len(scans.cutoffs) == 36

    scans.cutoffs.clear()
    real = history.snapshot_horizon
    monkeypatch.setattr(history, "snapshot_horizon", lambda connection: real(connection) + (1 << 32))
    assert _run(db).scope == "full: transaction id epoch changed" and len(scans.cutoffs) == 36


def test_the_input_tables_reject_updates_and_deletes_so_an_xmin_is_the_age_of_the_row(db: Any) -> None:
    _record_filing(db, cik=320193, published="2025-01-10T00:00:00+00:00")
    for statement in ("update raw.fetches set byte_length = 2", "delete from raw.fetches"):
        with pytest.raises(psycopg.Error):
            db.execute(statement)
        db.rollback()
    triggers = db.execute(
        "select c.relname from pg_trigger t join pg_class c on c.oid = t.tgrelid where not t.tgisinternal"
        " and (t.tgtype & 24) = 24 and c.relname in ('fetches', 'capture_source_vintages',"
        " 'capture_normalized_observations')"
    ).fetchall()
    assert {name for (name,) in triggers} >= {"fetches", "capture_source_vintages", "capture_normalized_observations"}


def test_freezing_a_row_does_not_change_its_xmin(database_url: str, db: Any) -> None:
    _record_filing(db, cik=320193, published="2025-01-10T00:00:00+00:00")
    before = db.execute("select xmin::text from raw.fetches").fetchone()[0]
    with psycopg.connect(database_url, autocommit=True) as admin:
        admin.execute("vacuum (freeze) raw.fetches")
    assert db.execute("select xmin::text from raw.fetches").fetchone()[0] == before
