"""#2158: the weekly standard history visits only the cutoffs whose inputs changed since the last good run."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from data_engine.datahub.standards import history
from data_engine.datahub.standards.backfill import BackfillReport
from data_engine.datahub.standards.planner import UniverseIssuer
from truealpha_runtime.testing import isolated_test_database

pytestmark = pytest.mark.deps

STANDARD = "employees_total"
UNIVERSE = "universe-list:qqq"
TICK = datetime(2026, 12, 21, 9, 7, tzinfo=UTC)
ISSUERS = [
    UniverseIssuer(issuer_id="issuer:cik:0000320193", ticker="AAPL", listing_id="listing:xnas:aapl", cik=320193),
    UniverseIssuer(issuer_id="issuer:cik:0000789019", ticker="MSFT", listing_id="listing:xnas:msft", cik=789019),
]


@pytest.fixture
def db() -> Iterator[psycopg.Connection[Any]]:
    """A private migrated database: the history run commits, so it must not share the test transaction."""
    with isolated_test_database("history") as url, psycopg.connect(url) as connection:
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


def _record_filing(connection: Any, *, cik: int, published: str, form: str = "10-K") -> None:
    """A filing recorded after the last run (recorded_at is later than the watermark)."""
    connection.execute(
        "insert into raw.fetches (source, source_record_id, payload_sha256, object_uri, content_type, byte_length,"
        " source_published_at, fetched_at, recorded_at, metadata) values ('sec', %s, %s, 's3://truealpha-raw/x', 'text/html', 1,"
        " %s, now(), clock_timestamp(), %s::jsonb)",
        (
            f"filing-document:CIK{cik:010d}:0001",
            hashlib.sha256(f"{cik}-{published}-{form}".encode()).hexdigest(),
            published,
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
