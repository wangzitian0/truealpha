"""#495 (3/3): DB-mediated manual trigger — migration 0034 + the Dagster sensor.

Proves the whole Postgres-mediated handshake (init.md §2.2) without any
network path between app and daemon:

  * app_runtime may INSERT a request and read it back, cannot UPDATE it;
  * the sensor turns a pending row into exactly one RunRequest carrying the
    requested executed_at, and marks the row consumed with the run_key;
  * a second evaluation yields nothing (consume-once);
  * consumed rows are immutable and nothing can DELETE the audit trail;
  * a request may ask for a forced vendor fetch (#874), and the launched run's config
    says so; a request that does not ask launches an ordinary tick.

Skips without a local Postgres; ci-python/ci-db run it migrated.
"""

from datetime import UTC, datetime

import dagster as dg
import psycopg
import pytest
from data_engine.dagster_defs import pipeline_trigger_sensor

pytestmark = pytest.mark.deps

_EXECUTED_AT = datetime(2026, 7, 27, 22, 15, tzinfo=UTC)


def _insert_request(connection, dedupe_key: str, *, force_fetch: bool | None = None) -> int:
    if force_fetch is None:
        # The pre-#874 statement shape, verbatim: an app that never names the column
        # must keep working, and must launch an unforced tick.
        return connection.execute(
            "insert into ops.pipeline_trigger_requests (job_name, executed_at, requested_by, dedupe_key) "
            "values ('topt_live_pipeline', %s, 'principal:owner', %s) returning request_id",
            (_EXECUTED_AT, dedupe_key),
        ).fetchone()[0]
    return connection.execute(
        "insert into ops.pipeline_trigger_requests (job_name, executed_at, requested_by, dedupe_key, force_fetch) "
        "values ('topt_live_pipeline', %s, 'principal:owner', %s, %s) returning request_id",
        (_EXECUTED_AT, dedupe_key, force_fetch),
    ).fetchone()[0]


def test_app_runtime_can_insert_and_read_but_not_update(connection) -> None:
    connection.execute("set local role app_runtime")
    request_id = _insert_request(connection, "test-grant-shape")
    assert connection.execute(
        "select consumed_at from ops.pipeline_trigger_requests where request_id = %s", (request_id,)
    ).fetchone() == (None,)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        connection.execute(
            "update ops.pipeline_trigger_requests set launched_run_key = 'forged' where request_id = %s",
            (request_id,),
        )


def test_sensor_launches_once_with_requested_executed_at_and_consumes(connection, monkeypatch) -> None:
    # dedupe_key must be fresh per test run: the row below is COMMITTED (the
    # sensor opens its own connection) and the table is append-only, so a
    # reused key would collide with the previous run's audit row.
    import uuid

    dedupe_key = f"test-sensor-{uuid.uuid4().hex[:12]}"
    request_id = _insert_request(connection, dedupe_key)
    connection.commit()  # the sensor opens its own connection and must see the row
    try:
        monkeypatch.setattr(psycopg, "connect", lambda *a, **k: _reuse(connection))
        context = dg.build_sensor_context()

        requests = list(pipeline_trigger_sensor(context))
        assert len(requests) == 1
        assert requests[0].run_key == f"manual:{dedupe_key}"
        tick_config = requests[0].run_config["ops"]["run_topt_live_tick"]["config"]
        assert tick_config["executed_at"] == _EXECUTED_AT.isoformat()
        assert tick_config["force_fetch"] is False

        consumed_at, run_key = connection.execute(
            "select consumed_at, launched_run_key from ops.pipeline_trigger_requests where request_id = %s",
            (request_id,),
        ).fetchone()
        assert consumed_at is not None and run_key == f"manual:{dedupe_key}"

        assert list(pipeline_trigger_sensor(dg.build_sensor_context())) == []

        with pytest.raises(psycopg.errors.CheckViolation):
            connection.execute(
                "update ops.pipeline_trigger_requests set launched_run_key = 'again' where request_id = %s",
                (request_id,),
            )
    finally:
        connection.rollback()
        _cleanup(connection)


def test_delete_is_rejected_even_for_the_owner_role(connection) -> None:
    request_id = _insert_request(connection, "test-no-delete")
    with pytest.raises(psycopg.errors.CheckViolation):
        connection.execute("delete from ops.pipeline_trigger_requests where request_id = %s", (request_id,))


class _reuse:
    """Context manager handing the sensor the test's own connection so its
    reads/writes stay inside this test's transaction... except the fixture
    row above is committed, so `_cleanup` removes it afterwards."""

    def __init__(self, connection):
        self._connection = connection

    def __enter__(self):
        return self._connection

    def __exit__(self, *exc):
        return False


def _cleanup(connection) -> None:
    # The table rejects DELETE by trigger; committed test rows are neutralized
    # by consuming them (if the sensor has not already) so reruns stay clean —
    # dedupe_key is unique, so a NEW key per test run is the real isolation.
    connection.execute(
        "update ops.pipeline_trigger_requests set consumed_at = clock_timestamp(), "
        "launched_run_key = 'test-cleanup' where dedupe_key like 'test-sensor-%' and consumed_at is null"
    )
    connection.commit()


@pytest.mark.parametrize(
    "tick", [t for t in __import__("data_engine.lanes.capture", fromlist=["TICKS"]).TICKS], ids=lambda t: t.key
)
def test_sensor_dispatches_every_declared_tick_to_its_own_op(connection, monkeypatch, tick) -> None:
    """#72 scope 4: dispatch is derived from the declarations, so a new universe is
    triggerable without editing the sensor. Each declared job name must launch its
    own job with the config keyed by its own op name."""
    import uuid

    dedupe_key = f"test-tick-{tick.key}-{uuid.uuid4().hex[:12]}"
    request_id = connection.execute(
        "insert into ops.pipeline_trigger_requests (job_name, executed_at, requested_by, dedupe_key) "
        "values (%s, %s, %s, %s) returning request_id",
        (tick.job_name, _EXECUTED_AT, "test", dedupe_key),
    ).fetchone()[0]
    connection.commit()
    try:
        monkeypatch.setattr(psycopg, "connect", lambda *a, **k: _reuse(connection))
        requests = list(pipeline_trigger_sensor(dg.build_sensor_context()))
        assert len(requests) == 1 and requests[0].job_name == tick.job_name
        assert set(requests[0].run_config["ops"]) == {tick.op_name}
        assert requests[0].run_config["ops"][tick.op_name]["config"]["executed_at"] == _EXECUTED_AT.isoformat()
        assert request_id is not None
    finally:
        connection.rollback()
        _cleanup(connection)


@pytest.mark.parametrize("force_fetch", [True, False])
def test_sensor_passes_the_requested_force_fetch_to_the_tick(connection, monkeypatch, force_fetch) -> None:
    """#874: the admin page's "force a fresh vendor fetch" reaches the op config the
    tick reads; the run_key stays the request's own, so redelivery is still harmless."""
    import uuid

    dedupe_key = f"test-sensor-force-{uuid.uuid4().hex[:12]}"
    connection.execute("set local role app_runtime")  # the app's grant, as the admin route writes it
    _insert_request(connection, dedupe_key, force_fetch=force_fetch)
    connection.commit()
    try:
        monkeypatch.setattr(psycopg, "connect", lambda *a, **k: _reuse(connection))
        requests = [
            r for r in pipeline_trigger_sensor(dg.build_sensor_context()) if r.run_key == f"manual:{dedupe_key}"
        ]
        assert len(requests) == 1
        tick_config = requests[0].run_config["ops"]["run_topt_live_tick"]["config"]
        assert tick_config == {"executed_at": _EXECUTED_AT.isoformat(), "force_fetch": force_fetch}
    finally:
        connection.rollback()
        _cleanup(connection)


def test_force_fetch_is_immutable_once_requested(connection) -> None:
    """The request row is an audit trail: what was asked for cannot be rewritten
    before the sensor reads it."""
    request_id = _insert_request(connection, "test-force-immutable", force_fetch=True)
    with pytest.raises(psycopg.errors.CheckViolation):
        connection.execute(
            "update ops.pipeline_trigger_requests set force_fetch = false where request_id = %s",
            (request_id,),
        )


def test_sensor_consumes_requests_on_a_schema_the_874_migration_has_not_reached(connection, monkeypatch) -> None:
    """Rolling deploy (Copilot on #892): migrations apply when llm-service boots, so a
    data-engine image can start before `force_fetch` exists. The sensor must keep
    consuming requests (as unforced ticks; no request can ask for more on that schema)
    instead of failing every poll. The pre-#874 shape is rebuilt inside this test's
    transaction and rolled back afterwards."""
    connection.execute("drop trigger validate_trigger_update on ops.pipeline_trigger_requests")
    connection.execute("drop view if exists staging.pipeline_trigger_requests")
    connection.execute("alter table ops.pipeline_trigger_requests drop column force_fetch")
    dedupe_key = "test-sensor-pre-874-schema"
    request_id = _insert_request(connection, dedupe_key)
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: _reuse_without_commit(connection))

    requests = [r for r in pipeline_trigger_sensor(dg.build_sensor_context()) if r.run_key == f"manual:{dedupe_key}"]

    assert len(requests) == 1
    assert requests[0].run_config["ops"]["run_topt_live_tick"]["config"] == {
        "executed_at": _EXECUTED_AT.isoformat(),
        "force_fetch": False,
    }
    assert connection.execute(
        "select launched_run_key from ops.pipeline_trigger_requests where request_id = %s", (request_id,)
    ).fetchone() == (f"manual:{dedupe_key}",)


class _reuse_without_commit(_reuse):
    """`_reuse`, but the sensor's commit is swallowed so the schema edits above stay
    inside the transaction the fixture rolls back."""

    def __enter__(self):
        connection = self._connection

        class _Uncommitted:
            def execute(self, *args, **kwargs):
                return connection.execute(*args, **kwargs)

            def commit(self) -> None:
                return None

        return _Uncommitted()


def test_consume_head_rollback_requests_advances_with_original_cutoff_and_is_idempotent() -> None:
    """Head rollback requests append sequence+1 using the target run's cutoff or mark consumed when already at target."""
    from datetime import timedelta

    from data_engine.contracts.evidence_graph import (
        CurrentPointer,
        CurrentPointerKey,
        EvidenceNodeKind,
        EvidenceNodeRef,
    )
    from data_engine.lanes import triggers
    from truealpha_contracts.common import CaptureEnvironment, canonical_sha256

    target_run = f"capture-run:{'a' * 64}"
    current_run = f"capture-run:{'b' * 64}"
    original_cutoff = datetime(2026, 11, 10, 0, 0, tzinfo=UTC)
    key = CurrentPointerKey(
        environment=CaptureEnvironment.STAGING,
        universe_id="universe:topt-us-v1",
        universe_version="2026-11-01",
        factor_id="gross_profit_per_employee",
    )
    head_ptr = CurrentPointer(
        key=key,
        target_run=EvidenceNodeRef(kind=EvidenceNodeKind.CAPTURE_RUN, node_id=current_run),
        sequence=2,
        previous_run=EvidenceNodeRef(kind=EvidenceNodeKind.CAPTURE_RUN, node_id=f"capture-run:{'c' * 64}"),
        advanced_at=original_cutoff + timedelta(days=5),
    )

    class _FakeRes:
        def __init__(self, rows: list[tuple]):
            self._rows = rows

        def fetchone(self):
            return self._rows[0] if self._rows else None

        def fetchall(self):
            return self._rows

    class _FakeTx:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    class _FakeConn:
        def __init__(self, requests: list[tuple], *, valid_runs: set[str] | None = None):
            self.requests = requests
            self.valid_runs = valid_runs if valid_runs is not None else {target_run, current_run}
            self.updates: list[tuple[str, int]] = []
            self.current_head = head_ptr

        def transaction(self):
            return _FakeTx()

        def execute(self, sql: str, params=()):
            low = sql.lower()
            if "to_regclass('ops.head_rollback_requests')" in low:
                return _FakeRes([("ops.head_rollback_requests",)])
            if "from ops.head_rollback_requests" in low:
                return _FakeRes(self.requests)
            if "from staging.evidence_nodes" in low:
                return _FakeRes([(1,)] if str(params[0]) in self.valid_runs else [])
            if "from raw.capture_runs" in low:
                return _FakeRes([(original_cutoff,)])
            if "update ops.head_rollback_requests" in low:
                self.updates.append((str(params[0]), int(params[1])))
                return _FakeRes([])
            return _FakeRes([])

    advances: list[CurrentPointer] = []

    class _FakeRepo:
        def __init__(self, conn: _FakeConn):
            self._conn = conn

        def head(self, k: CurrentPointerKey):
            return self._conn.current_head

        def advance(self, pointer: CurrentPointer):
            advances.append(pointer)
            self._conn.current_head = pointer
            return pointer

    orig_repo = triggers.PostgresEvidenceGraphRepository
    triggers.PostgresEvidenceGraphRepository = _FakeRepo  # type: ignore[misc]
    try:
        conn1 = _FakeConn(
            [
                (
                    11,
                    "staging",
                    key.universe_id,
                    key.universe_version,
                    key.factor_id,
                    target_run,
                    original_cutoff + timedelta(days=10),
                )
            ]
        )
        res1 = triggers.consume_head_rollback_requests(conn1)
        assert len(advances) == 1
        assert advances[0].sequence == 3
        assert advances[0].previous_run is not None and advances[0].previous_run.node_id == current_run
        assert advances[0].target_run.node_id == target_run
        assert advances[0].advanced_at == original_cutoff
        assert res1 == [advances[0].pointer_id]
        assert conn1.updates == [(advances[0].pointer_id, 11)]

        # Second request pointing to an already active target run completes idempotently without advancing.
        same_target = f"capture-run:{canonical_sha256({'run': 'same'})}"
        assert len(same_target) > 20
        conn2 = _FakeConn(
            [(12, "staging", key.universe_id, key.universe_version, key.factor_id, current_run, original_cutoff)]
        )
        res2 = triggers.consume_head_rollback_requests(conn2)
        assert len(advances) == 1
        assert res2 == [head_ptr.pointer_id]
        assert conn2.updates == [(head_ptr.pointer_id, 12)]

        # Missing evidence node is marked rejected without crashing or wedging subsequent rollback requests.
        missing_run = f"capture-run:{canonical_sha256({'run': 'missing'})}"
        conn3 = _FakeConn(
            [(13, "staging", key.universe_id, key.universe_version, key.factor_id, missing_run, original_cutoff)],
            valid_runs=set(),
        )
        res3 = triggers.consume_head_rollback_requests(conn3)
        assert len(advances) == 1
        assert res3 == ["rejected:ValueError"]
        assert conn3.updates == [("rejected:ValueError", 13)]
    finally:
        triggers.PostgresEvidenceGraphRepository = orig_repo  # type: ignore[misc]
