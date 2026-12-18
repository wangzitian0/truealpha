"""A tick registers its release manifest without holding the row through its transaction (#2138).

The manifest id is the same for every tick of a release, so the first tick after a deploy writes
the row and every other tick writes the same one. `staging.contract_objects` is keyed on the id.
A tick runs in one transaction that commits minutes later, so a second tick that started at the
same time waited on the first one's uncommitted row until `lock_timeout` (30 s in
`data_engine.db.connect`) and failed with `LockNotAvailable ... while inserting index tuple ... in
relation "contract_objects"`. After a deploy the boot sensor starts two such ticks at once.

Each test uses a database of its own, because a test commits and holds a second connection.
"""

from __future__ import annotations

from collections.abc import Iterator

import psycopg
import pytest
from data_engine.datahub.capture_core.composition import register_release_manifest
from truealpha_runtime.testing import isolated_test_database

pytestmark = pytest.mark.deps


@pytest.fixture
def database() -> Iterator[str]:
    with isolated_test_database("relmanifest") as url:
        yield url


def _manifest_ids(database: str) -> list[str]:
    with psycopg.connect(database) as connection:
        return [
            str(row[0])
            for row in connection.execute(
                "select contract_id from staging.contract_objects where contract_kind = 'release_manifest'"
            ).fetchall()
        ]


def test_a_second_tick_does_not_wait_for_the_row_of_a_tick_that_is_still_running(database: str) -> None:
    with (
        psycopg.connect(database) as first,
        psycopg.connect(database, options="-c lock_timeout=1000") as second,
    ):
        first_id = register_release_manifest(first)
        first.execute("select 1")  # the first tick's transaction stays open, as in a tick
        # Before the fix this waited for the first tick's uncommitted row until lock_timeout.
        assert register_release_manifest(second) == first_id
        second.commit()
        first.commit()
    assert _manifest_ids(database) == [first_id]


def test_the_manifest_row_is_visible_to_other_connections_when_the_call_returns(database: str) -> None:
    with psycopg.connect(database) as tick:
        manifest_id = register_release_manifest(tick)
        assert _manifest_ids(database) == [manifest_id]  # the tick has not committed its own work
        tick.rollback()
    assert _manifest_ids(database) == [manifest_id]
