"""A tick does not rewrite an issuer profile that has not changed (#2154).

`persist_issuer_profiles` upserted every profile on every tick and set `recorded_at` to the statement
time, so every tick updated every profile it touched. A tick runs in one transaction that commits
minutes later, so the update held the row until then. On Production, 2026-12-17 and 2026-12-18, the
`qqq_live_pipeline` tick (23:20Z, 2233 s) still held 97 profiles at 23:47Z; the canary tick wrote the
same 5 profiles, waited until `lock_timeout` (30 s in `data_engine.db.connect`) and failed with
`LockNotAvailable ... while inserting index tuple ... in relation "issuer_profiles"`.

Each test uses a database of its own, because a test commits and holds a second connection.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime

import psycopg
import pytest
from data_engine.datahub.capture_core.issuer_registry import IssuerClassification, persist_issuer_profiles
from factors.snapshot_inputs import OperatingBranch
from truealpha_runtime.testing import isolated_test_database

pytestmark = pytest.mark.deps

ISSUER = "11111111-1111-1111-1111-111111111111"
CIK = 320193
CUTOFF = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def database() -> Iterator[str]:
    with isolated_test_database("issuerprof") as url:
        yield url


def _classification(**overrides: str | None) -> IssuerClassification:
    values: dict[str, str | None] = {
        "sic": "3571",
        "sic_description": "Electronic Computers",
        "fiscal_year_end": "0930",
        "primary_exchange": "Nasdaq",
        "entity_type": "operating",
    }
    values.update(overrides)
    return IssuerClassification(operating_branch=OperatingBranch.NON_FINANCIAL, **values)  # type: ignore[arg-type]


def _persist(connection: psycopg.Connection, classification: IssuerClassification, knowable_at: datetime) -> int:
    return persist_issuer_profiles(
        connection,
        classifications={CIK: classification},
        issuer_ids_by_cik={CIK: [ISSUER]},
        knowable_at=knowable_at,
    )


def _row(database: str) -> tuple[object, ...]:
    with psycopg.connect(database) as connection:
        row = connection.execute(
            "select sic, sic_description, knowable_at, recorded_at from staging.issuer_profiles where issuer_id = %s::uuid",
            (ISSUER,),
        ).fetchone()
    assert row is not None
    return row


def test_a_second_tick_does_not_wait_for_a_tick_that_is_still_running(database: str) -> None:
    with psycopg.connect(database) as seed:
        _persist(seed, _classification(), CUTOFF)
        seed.commit()
    with (
        psycopg.connect(database) as first,
        psycopg.connect(database, options="-c lock_timeout=1000") as second,
    ):
        # The first tick finds the same profile and keeps its transaction open, as a tick does.
        assert _persist(first, _classification(), CUTOFF) == 0
        first.execute("select 1")
        # Before the fix this waited for the first tick's update until lock_timeout.
        assert _persist(second, _classification(), CUTOFF) == 0
        second.commit()
        first.commit()


def test_an_unchanged_profile_keeps_its_recorded_at(database: str) -> None:
    with psycopg.connect(database) as connection:
        assert _persist(connection, _classification(), CUTOFF) == 1
        connection.commit()
    before = _row(database)
    with psycopg.connect(database) as connection:
        assert _persist(connection, _classification(), CUTOFF) == 0
        connection.commit()
    assert _row(database) == before


def test_a_changed_profile_is_still_written(database: str) -> None:
    with psycopg.connect(database) as connection:
        _persist(connection, _classification(sic_description="Electronic Computers"), CUTOFF)
        connection.commit()
    before = _row(database)
    with psycopg.connect(database) as connection:
        assert _persist(connection, _classification(sic_description="Computer Hardware"), CUTOFF) == 1
        connection.commit()
    after = _row(database)
    assert after[1] == "Computer Hardware"
    assert after[3] > before[3]  # type: ignore[operator]


def test_an_empty_new_value_keeps_the_stored_one_and_an_earlier_knowable_at_wins(database: str) -> None:
    with psycopg.connect(database) as connection:
        _persist(connection, _classification(), CUTOFF)
        connection.commit()
    before = _row(database)
    with psycopg.connect(database) as connection:
        # `coalesce` keeps the stored sic when the new one is empty; a later cutoff does not move knowable_at.
        assert _persist(connection, _classification(sic=None), datetime(2026, 12, 20, tzinfo=UTC)) == 0
        connection.commit()
    assert _row(database) == before
    with psycopg.connect(database) as connection:
        # An earlier cutoff moves knowable_at back: that is a change, so the row is written.
        assert _persist(connection, _classification(), datetime(2026, 11, 1, tzinfo=UTC)) == 1
        connection.commit()
    assert _row(database)[2] == datetime(2026, 11, 1, tzinfo=UTC)
