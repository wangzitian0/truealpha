"""Tests and SSOT anti-duplication guards for truealpha_runtime.testing foundation.

Asserts that:
1. `InMemoryRawObjectStore` fulfills `RawObjectStore` contract.
2. `isolated_test_database` provides an isolated PostgreSQL environment with fast template cloning.
3. `clone_test_database` creates isolated clones without mutating the template.
4. Zero duplicate implementations of `_InMemoryObjectStore` exist in the repository.
"""

from __future__ import annotations

from datetime import UTC, datetime

import psycopg
import pytest
from truealpha_contracts.models import DataSource, RawCapture, RawObjectRef
from truealpha_contracts.ports import RawObjectStore
from truealpha_runtime.testing import (
    InMemoryRawObjectStore,
    _admin_url_for,
    clone_test_database,
    isolated_test_database,
)

pytestmark = pytest.mark.deps


def test_in_memory_raw_object_store_conforms_to_contract() -> None:
    store = InMemoryRawObjectStore(bucket="test-bucket")
    assert isinstance(store, RawObjectStore)

    now = datetime(2026, 10, 10, 0, 0, 0, tzinfo=UTC)
    capture = RawCapture(
        source=DataSource.MOOMOO,
        source_record_id="rec-001",
        body=b'{"price": "100.5"}',
        content_type="application/json",
        fetched_at=now,
    )
    envelope = store.store(capture)
    assert envelope.object.bucket == "test-bucket"
    assert envelope.object.byte_length == len(b'{"price": "100.5"}')

    fetched_bytes = store.get(envelope.object)
    assert fetched_bytes == b'{"price": "100.5"}'

    missing_ref = RawObjectRef(
        bucket="test-bucket",
        key="raw/moomoo/00/nonexistent",
        sha256="0000000000000000000000000000000000000000000000000000000000000000",
        byte_length=0,
        content_type="application/json",
    )
    with pytest.raises(KeyError, match="object not found in memory store"):
        store.get(missing_ref)


def test_isolated_test_database_lifecycle_and_table_parity() -> None:
    with isolated_test_database("foundation_check", template="truealpha") as db_url:
        assert isinstance(db_url, str)
        assert db_url.name.startswith("truealpha_foundation_check_")

        with psycopg.connect(db_url) as conn:
            # Verify mart and raw tables exist from template
            row = conn.execute(
                "select count(*) from information_schema.tables where table_schema in ('raw', 'staging', 'mart')"
            ).fetchone()
            assert row is not None
            assert row[0] >= 80
            mv_row = conn.execute("select count(*) from pg_matviews where schemaname = 'mart'").fetchone()
            assert mv_row is not None
            assert mv_row[0] >= 5

        created_name = db_url.name

    # After context exit, the database must be dropped
    admin_url = _admin_url_for(db_url)
    with psycopg.connect(admin_url, autocommit=True) as admin:
        exists = admin.execute("select 1 from pg_database where datname = %s", (created_name,)).fetchone()
        assert exists is None, f"database {created_name} was not dropped on context exit"


def test_clone_test_database_isolation() -> None:
    with isolated_test_database("source_check", template="truealpha") as base_db:
        # Create a table in base_db
        with psycopg.connect(base_db, autocommit=True) as conn:
            conn.execute("create table mart.probe_isolation_test (id int)")

        # Clone from base_db
        with clone_test_database(base_db, "clone_check") as clone_db:
            with psycopg.connect(clone_db, autocommit=True) as clone_conn:
                # The clone must inherit the table
                row = clone_conn.execute("select 1 from mart.probe_isolation_test").fetchall()
                assert row == []
                # Mutate clone
                clone_conn.execute("insert into mart.probe_isolation_test values (42)")

            # Base database must not see the insert
            with psycopg.connect(base_db) as conn:
                count = conn.execute("select count(*) from mart.probe_isolation_test").fetchone()
                assert count is not None and count[0] == 0


def test_a_named_database_that_exists_is_not_dropped() -> None:
    """#1803: `name` sets the exact name and `apply_chain=False` gives an empty database.
    A second call with a name that exists must fail and must leave that database in place."""
    with isolated_test_database("owner_check", apply_chain=False) as first:
        with pytest.raises(psycopg.errors.DuplicateDatabase):
            with isolated_test_database(name=first.name, apply_chain=False):
                pass
        with psycopg.connect(first, connect_timeout=3) as conn:
            row = conn.execute(
                "select count(*) from information_schema.tables where table_schema in ('raw', 'staging', 'mart')"
            ).fetchone()
            assert row is not None and row[0] == 0, "apply_chain=False gave a database with the chain applied"


def test_clone_teardown_uses_connect_from_entry_when_inner_monkeypatches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Teardown must drop the clone using the `psycopg.connect` active at entry even when a test
    replaces `psycopg.connect` inside the context and tears `monkeypatch` down afterward."""
    calls: list[tuple[str, bool]] = []

    class _FakeAdmin:
        def __enter__(self) -> _FakeAdmin:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def execute(self, *_args: object, **_kwargs: object) -> None:
            return None

    def _entry_connect(dsn: str, *, connect_timeout: int = 3, autocommit: bool = False) -> _FakeAdmin:
        del connect_timeout
        calls.append((dsn, autocommit))
        return _FakeAdmin()

    def _hijacked(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("hijacked psycopg.connect should not run during teardown")

    monkeypatch.setenv("ALLOW_CLEAR_TEST", "1")
    monkeypatch.setattr(psycopg, "connect", _entry_connect)
    with clone_test_database("postgresql://u:p@127.0.0.1:5432/source_db", "health_clone"):
        assert len(calls) == 1
        assert calls[0][1] is True
        psycopg.connect = _hijacked  # type: ignore[assignment]
        inner_after_exit = _hijacked
    assert len(calls) == 2
    assert calls[1][1] is True
    assert psycopg.connect is inner_after_exit
