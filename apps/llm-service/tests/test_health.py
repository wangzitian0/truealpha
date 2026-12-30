import json
import re
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg
import pytest
from fastapi.testclient import TestClient
from infra2_sdk.service import ProbeResult
from llm_service import main
from llm_service.main import app
from pydantic import SecretStr
from truealpha_runtime.testing import clone_test_database, db_writes_allowed, isolated_test_database

pytestmark = pytest.mark.smoke

#: A test value for the MCP credential; the deployment generates the real one.
MCP_TEST_TOKEN = "test-mcp-token"


def _stub_healthy_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    import infra2_sdk.storage as sdk_storage
    from truealpha_runtime.checks import GraphStoreCheck

    monkeypatch.setattr(
        sdk_storage.Postgres,
        "probe",
        lambda self, *, name="database", **_k: ProbeResult(name=name, ok=True, detail="ok", duration_ms=0.1),
    )
    monkeypatch.setattr(
        GraphStoreCheck,
        "probe",
        lambda self: ProbeResult(name=self.name, ok=True, detail="ok", duration_ms=0.1),
    )
    _stub_healthy_s3(monkeypatch)
    monkeypatch.setattr(main.settings, "mcp_bearer_token", SecretStr(MCP_TEST_TOKEN))


def _stub_healthy_s3(monkeypatch: pytest.MonkeyPatch) -> None:
    import infra2_sdk.storage as sdk_storage

    monkeypatch.setattr(main.settings, "s3_endpoint", "http://s3.local")
    monkeypatch.setattr(main.settings, "s3_access_key", "s3local")
    monkeypatch.setattr(main.settings, "s3_secret_key", SecretStr("s3secret"))
    monkeypatch.setattr(
        sdk_storage.S3,
        "probe",
        lambda self, *, name="s3", check_bucket=True: ProbeResult(name=name, ok=True, detail="ok", duration_ms=0.1),
    )


def _stub_no_db_when_unarmed(monkeypatch: pytest.MonkeyPatch) -> None:
    if not db_writes_allowed():

        def _offline(*_a: object, **_k: object) -> object:
            raise psycopg.OperationalError("no ambient database in unit test")

        monkeypatch.setattr(psycopg, "connect", _offline)


def test_health(monkeypatch: pytest.MonkeyPatch):
    def _offline(*_a: object, **_k: object) -> object:
        raise psycopg.OperationalError("database unavailable")

    monkeypatch.setattr(psycopg, "connect", _offline)
    monkeypatch.setattr(main.settings, "s3_endpoint", "")
    monkeypatch.setattr(main.settings, "mcp_bearer_token", None)
    monkeypatch.setattr(main.settings, "mcp_readonly_token", None)
    resp = TestClient(app).get("/health")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload.pop("governed_pointers") == "unknown"
    assert payload.pop("nightly_verdicts") == "unknown"
    assert payload.pop("verdicts") == [
        {"name": "nightly_verdicts", "ok": None, "critical": True, "detail": "unknown"}
    ]
    checks = payload.pop("checks")
    assert set(checks) == {"database", "graph_store", "mcp", "object_storage"}
    for name in ("database", "graph_store", "mcp", "object_storage"):
        assert checks[name]["ok"] is False
        assert checks[name]["detail"] == "failed"
        assert isinstance(checks[name]["duration_ms"], float)
    assert payload == {
        "status": "degraded",
        "service": "truealpha-llm-service",
        "version": "unknown",
        "git_sha": "unknown",
        "reasons": ["database: failed", "graph_store: failed", "mcp: failed", "object_storage: failed"],
        "data_engine_git_sha": "unknown",
        "data_engine_image_digest": "unknown",
    }


def test_health_when_all_dependencies_are_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_no_db_when_unarmed(monkeypatch)
    _stub_healthy_checks(monkeypatch)
    with TestClient(app) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["status"] == "healthy"
    assert payload["reasons"] == []
    assert set(payload["checks"]) == {"database", "graph_store", "mcp", "object_storage"}
    assert all(entry["ok"] is True and entry["detail"] == "ok" for entry in payload["checks"].values())


def test_health_reports_the_deployed_git_sha() -> None:
    """#508: infra2 deploy health probes use this to confirm the deployed release is live."""
    from truealpha_runtime.testing import run_python_probe

    probe = (
        "import json, psycopg\n"
        "from fastapi.testclient import TestClient\n"
        "from llm_service.main import app\n"
        "def _offline(*_a, **_k):\n"
        "    raise psycopg.OperationalError('no ambient database in unit test')\n"
        "psycopg.connect = _offline\n"
        "print('HEALTH_JSON:' + json.dumps(TestClient(app).get('/health').json()))\n"
    )
    res = run_python_probe(probe, {"GIT_COMMIT_SHA": "abc1234", "SERVICE_VERSION": "abc1234"})
    assert res.returncode == 0, res.stderr
    health_lines = [line for line in res.stdout.splitlines() if line.startswith("HEALTH_JSON:")]
    assert health_lines, res.stdout
    payload = json.loads(health_lines[-1].removeprefix("HEALTH_JSON:"))
    assert payload["status"] in {"healthy", "degraded"}
    assert payload["git_sha"] == "abc1234"
    assert payload["version"] == "abc1234"


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _VerdictsOnly:
    """A connection whose only readable relation is ops.nightly_verdicts: every other read
    fails the way a database that predates it does, and must not take this one down."""

    class _Cursor:
        def __init__(self, connection: "_VerdictsOnly") -> None:
            self.connection = connection
            self._result = _Rows([])

        def __enter__(self) -> "_VerdictsOnly._Cursor":
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

        def execute(self, sql: str, *args: object) -> "_VerdictsOnly._Cursor":
            if sql.startswith(("set local role ", "select set_config(")):
                self._result = _Rows([])
            else:
                self._result = self.connection.execute(sql, *args)
            return self

        def fetchone(self) -> object:
            return self._result.fetchone()

        def fetchall(self) -> list[object]:
            return self._result.fetchall()

    def __init__(self, rows):
        self.rows = rows
        self.asked = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def cursor(self) -> _Cursor:
        return self._Cursor(self)

    def transaction(self):
        return nullcontext()

    def rollback(self):
        return None

    def execute(self, sql, *_args):
        import psycopg

        self.asked.append(sql)
        if "ops.nightly_verdicts" in sql:
            return _Rows(self.rows)
        raise psycopg.errors.UndefinedTable("relation does not exist")


def test_health_reports_the_newest_verdict_per_nightly_check(monkeypatch) -> None:
    """#876: `truealpha_tools.nightly_verdicts` pages from this field — the runner cannot reach the
    database. Each entry carries the check, when it ran (a timestamp, so the checker measures
    the age on its own clock), whether it was green, and its summary; the other facts' reads
    failing must not cost it."""
    from datetime import UTC, datetime

    import psycopg

    ran = datetime(2026, 9, 16, 0, 15, tzinfo=UTC)
    connection = _VerdictsOnly(
        [
            ("model_key_health", ran, False, "failed: auth-rejected: the provider answered HTTP 401"),
            ("output_invariants", ran, True, "19 held, 0 deferred, 0 empty"),
            ("theme_purity@topt", ran, True, "20/20 published"),
            ("market_data_freshness", ran, True, "fresh"),
        ]
    )
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: connection)
    payload = TestClient(app).get("/health").json()
    assert payload["nightly_verdicts"] == [
        {
            "check": "model_key_health",
            "ran_at": "2026-09-16T00:15:00+00:00",
            "ok": False,
            "summary": "failed: auth-rejected: the provider answered HTTP 401",
            "last_ok_at": None,
            "kind": "critical",
            "max_age_hours": 48.0,
        },
        {
            "check": "output_invariants",
            "ran_at": "2026-09-16T00:15:00+00:00",
            "ok": True,
            "summary": "19 held, 0 deferred, 0 empty",
            "last_ok_at": "2026-09-16T00:15:00+00:00",
            "kind": "critical",
            "max_age_hours": 48.0,
        },
        {
            "check": "theme_purity@topt",
            "ran_at": "2026-09-16T00:15:00+00:00",
            "ok": True,
            "summary": "20/20 published",
            "last_ok_at": "2026-09-16T00:15:00+00:00",
            "kind": "fact",
            "max_age_hours": 48.0,
        },
        {
            "check": "market_data_freshness",
            "ran_at": "2026-09-16T00:15:00+00:00",
            "ok": True,
            "summary": "fresh",
            "last_ok_at": "2026-09-16T00:15:00+00:00",
            "kind": "critical",
            "max_age_hours": 144.0,
        },
    ]
    # The read is the newest row per check, never every row of an append-only table.
    (verdict_sql,) = [sql for sql in connection.asked if "ops.nightly_verdicts" in sql]
    assert "distinct on (check_name)" in verdict_sql and "ran_at desc" in verdict_sql
    assert "last_ok_at" in verdict_sql and "ok is true" in verdict_sql
    # A cap would silently drop checks past it, which the tool then reports as missing.
    assert "limit" not in verdict_sql.lower()
    # Additive: every fact the endpoint reported before is still there.
    assert {"status", "git_sha", "data_engine_git_sha", "governed_pointers"} <= set(payload)


def test_health_hides_the_verdict_rows_of_a_universe_that_the_environment_does_not_schedule(
    monkeypatch, health_clock: list[float]
) -> None:
    """Staging schedules TOPT, QQQ, and S&P 500; production stops S&P 500. Append-only rows for
    unscheduled universes or retired checks are omitted by /health in the environment that stops them."""
    from datetime import UTC, datetime

    import psycopg
    from llm_service.config import settings

    ran = datetime(2026, 10, 19, 0, 45, tzinfo=UTC)
    rows = [
        ("theme_purity@topt", ran, True, "ok"),
        ("theme_purity@universe-list:qqq", ran, True, "ok"),
        ("question_coverage@universe-list:qqq", ran, True, "ok"),
        ("datahub_confidence_report@universe-list:qqq", ran, True, "ok"),
        ("theme_purity@universe-list:sp500", ran, True, "ok"),
        ("question_coverage@universe-list:sp500", ran, True, "ok"),
        ("datahub_confidence_report@universe-list:sp500", ran, True, "ok"),
        ("job_run_health", ran, True, "ok"),
        ("fetch_keys_once", ran, True, "ok: retired check row in append-only table"),
    ]
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _VerdictsOnly(rows))

    monkeypatch.setattr(settings, "environment", "staging")
    staging = [entry["check"] for entry in TestClient(app).get("/health").json()["nightly_verdicts"]]
    health_clock[0] += 10.0
    monkeypatch.setattr(settings, "environment", "production")
    production = [entry["check"] for entry in TestClient(app).get("/health").json()["nightly_verdicts"]]

    assert staging == [row[0] for row in rows if row[0] != "fetch_keys_once"]
    assert production == [
        row[0] for row in rows if row[0] != "fetch_keys_once" and not row[0].endswith("@universe-list:sp500")
    ]


def test_a_pending_verdict_is_reported_as_null_not_as_red(monkeypatch) -> None:
    """A pending verdict records `ok = null`. Coerced by `bool()`, a pending row would read as red."""
    from datetime import UTC, datetime

    import psycopg

    ran = datetime(2026, 9, 17, 6, 15, tzinfo=UTC)
    prior_ok = datetime(2026, 9, 16, 6, 15, tzinfo=UTC)
    connection = _VerdictsOnly([("topt_baseline", ran, None, "no scheduled or forced run yet", prior_ok)])
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: connection)
    payload = TestClient(app).get("/health").json()
    assert payload["nightly_verdicts"] == [
        {
            "check": "topt_baseline",
            "ran_at": "2026-09-17T06:15:00+00:00",
            "ok": None,
            "summary": "no scheduled or forced run yet",
            "last_ok_at": "2026-09-16T06:15:00+00:00",
            "kind": "critical",
            "max_age_hours": 48.0,
        }
    ]


def test_generic_verdicts_reports_critical_failures_for_sdk_health_response(monkeypatch) -> None:
    """#454: `verdicts` matches `HealthVerdict` and fails `critical_failures()` on bad/unknown/stale/missing rows."""
    from infra2_sdk.service import HealthResponse
    from llm_service.config import settings
    from truealpha_contracts.environment_contract import load_environment_contract

    contract = load_environment_contract()
    monkeypatch.setattr(settings, "environment", "staging")
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)

    # unknown
    unknown_verdicts = main._generic_verdicts("unknown", contract, now=now)
    unknown_resp = HealthResponse.model_validate(
        {"status": "healthy", "service": "s", "version": "v1", "git_sha": "abc", "checks": {}, "verdicts": unknown_verdicts, "reasons": []}
    )
    assert unknown_resp.critical_failures() == ("nightly_verdicts",)

    # false, none, stale, missing (plus a failing non-critical fact that must not fail critical_failures)
    fresh_ts = (now - timedelta(hours=1)).isoformat()
    stale_ts = (now - timedelta(hours=96)).isoformat()
    reported = [
        {"check": "model_key_health", "ran_at": fresh_ts, "ok": False, "kind": "critical", "max_age_hours": 48.0},
        {"check": "topt_baseline", "ran_at": fresh_ts, "ok": None, "kind": "critical", "max_age_hours": 48.0},
        {"check": "output_invariants", "ran_at": stale_ts, "ok": True, "kind": "critical", "max_age_hours": 48.0},
        {"check": "market_data_freshness", "ran_at": fresh_ts, "ok": True, "kind": "critical", "max_age_hours": 144.0},
        {"check": "llm_semantic_audit", "ran_at": fresh_ts, "ok": False, "kind": "fact", "max_age_hours": 48.0},
    ]
    verdicts = main._generic_verdicts(reported, contract, now=now)
    resp = HealthResponse.model_validate(
        {"status": "healthy", "service": "s", "version": "v1", "git_sha": "abc", "checks": {}, "verdicts": verdicts, "reasons": []}
    )
    failures = set(resp.critical_failures())
    assert {"model_key_health", "topt_baseline", "output_invariants", "job_run_health"} <= failures
    assert "market_data_freshness" not in failures
    assert "llm_semantic_audit" not in failures
    by_name = {entry["name"]: entry for entry in verdicts}
    assert by_name["output_invariants"]["detail"] == "stale"
    assert by_name["job_run_health"]["detail"] == "missing"


class _PointersOnly(_VerdictsOnly):
    """A connection whose only readable relations are the two the pointer read uses (#1062).
    Every other read fails the way a database that predates it does, and must not take this one
    down. `environments` are the rows of `mart.served_head_environments`; None makes that read fail."""

    def __init__(self, rows, environments=()):
        super().__init__(rows)
        self.environments = environments

    def execute(self, sql, *_args):
        self.asked.append(sql)
        if "mart.served_head_environments" in sql:
            if self.environments is None:
                raise psycopg.errors.UndefinedTable("relation does not exist")
            return _Rows(list(self.environments))
        if "mart.served_head" in sql:
            return _Rows(self.rows)
        raise psycopg.errors.UndefinedTable("relation does not exist")


#: The live head of each universe family, as `mart.served_head` returns it. One head is fresh,
#: one is stale and one is withheld. Each has its own cadence limit.
SERVED_ROWS = [
    (
        "universe:canary-us-2026-06-30",
        datetime(2026, 9, 3, 23, 47, tzinfo=UTC),
        Decimal("771.0123"),
        "stale",
        72,
        "older_than_30d",
        "unavailable",
    ),
    (
        "universe:qqq-us-2026-06-30",
        datetime(2026, 9, 23, 23, 20, tzinfo=UTC),
        Decimal("311.04"),
        "stale",
        72,
        "older_than_3d",
        "available",
    ),
    (
        "universe:topt-us-2026-03-31",
        datetime(2026, 10, 6, 1, 0, tzinfo=UTC),
        Decimal("5.04"),
        "fresh",
        72,
        None,
        "available",
    ),
]

#: The keys `/health` answered before #1062 and still answers. A new top-level key breaks the
#: tools and tests that compare the whole answer.
TOP_LEVEL_KEYS = {
    "status",
    "service",
    "version",
    "git_sha",
    "checks",
    "reasons",
    "data_engine_git_sha",
    "data_engine_image_digest",
    "governed_pointers",
    "nightly_verdicts",
    "verdicts",
}


def test_health_reports_each_pointer_with_its_label_limit_reason_and_availability(monkeypatch) -> None:
    """#1062: the endpoint reports what `mart.served_head` says, per universe, and adds no key
    at the top level. The age keeps the one-decimal rounding it always had."""
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _PointersOnly(SERVED_ROWS))
    payload = TestClient(app).get("/health").json()
    assert set(payload) == TOP_LEVEL_KEYS
    assert payload["governed_pointers"] == [
        {
            "universe_id": "universe:canary-us-2026-06-30",
            "advanced_at": "2026-09-03T23:47:00+00:00",
            "age_hours": 771.0,
            "freshness": "stale",
            "limit_hours": 72,
            "staleness_reason": "older_than_30d",
            "availability": "unavailable",
        },
        {
            "universe_id": "universe:qqq-us-2026-06-30",
            "advanced_at": "2026-09-23T23:20:00+00:00",
            "age_hours": 311.0,
            "freshness": "stale",
            "limit_hours": 72,
            "staleness_reason": "older_than_3d",
            "availability": "available",
        },
        {
            "universe_id": "universe:topt-us-2026-03-31",
            "advanced_at": "2026-10-06T01:00:00+00:00",
            "age_hours": 5.0,
            "freshness": "fresh",
            "limit_hours": 72,
            "staleness_reason": None,
            "availability": "available",
        },
    ]


def test_health_hides_the_pointer_rows_of_a_universe_that_the_environment_does_not_schedule(
    monkeypatch, health_clock: list[float]
) -> None:
    """#1416 / #1651 / #1661: staging schedules TOPT, QQQ, and S&P 500; production schedules TOPT and QQQ
    and leaves S&P 500 stopped. Historical one-off rows stay in `mart.served_head` and must be omitted where
    their environment does not schedule them."""
    from llm_service.config import settings

    rows = [
        (
            "universe:qqq-us-2026-09-30",
            datetime(2026, 9, 23, 23, 20, tzinfo=UTC),
            Decimal("366.0"),
            "stale",
            72,
            "older_than_3d",
            "available",
        ),
        (
            "universe:sp500-us-2026-09-30",
            datetime(2026, 9, 24, 1, 45, tzinfo=UTC),
            Decimal("366.0"),
            "stale",
            72,
            "older_than_3d",
            "available",
        ),
        (
            "universe:topt-us-2026-03-31",
            datetime(2026, 10, 6, 1, 0, tzinfo=UTC),
            Decimal("5.0"),
            "fresh",
            72,
            None,
            "available",
        ),
    ]
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _PointersOnly(rows))

    monkeypatch.setattr(settings, "environment", "staging")
    staging_resp = TestClient(app).get("/health")
    assert staging_resp.status_code == 200
    staging_pointers = staging_resp.json()["governed_pointers"]
    assert [entry["universe_id"] for entry in staging_pointers] == [
        "universe:qqq-us-2026-09-30",
        "universe:sp500-us-2026-09-30",
        "universe:topt-us-2026-03-31",
    ]

    health_clock[0] += 10.0
    monkeypatch.setattr(settings, "environment", "production")
    production_pointers = TestClient(app).get("/health").json()["governed_pointers"]
    assert [entry["universe_id"] for entry in production_pointers] == [
        "universe:qqq-us-2026-09-30",
        "universe:topt-us-2026-03-31",
    ]


def test_a_stale_or_withheld_head_does_not_turn_the_status_red(monkeypatch) -> None:
    """`status` is liveness: the deploy walk treats it as "the service is up". A frozen head is
    the freshness check's page, not a reason to take the service out of rotation."""
    _stub_healthy_checks(monkeypatch)
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _PointersOnly(SERVED_ROWS))
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "healthy"
    assert {entry["freshness"] for entry in response.json()["governed_pointers"]} >= {"stale", "fresh"}


def test_the_pointer_read_goes_through_the_served_head_and_computes_no_age(monkeypatch) -> None:
    connection = _PointersOnly(SERVED_ROWS)
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: connection)
    TestClient(app).get("/health")
    (pointer_sql,) = [sql for sql in connection.asked if sql == main.GOVERNED_POINTERS_SQL]
    assert connection.asked.count(pointer_sql) == 1 and len(connection.asked) >= 1
    lowered = " ".join(pointer_sql.lower().split())
    assert "from mart.served_head" in lowered
    # #1320: the view returns the live head of each universe family. The endpoint takes every row,
    # so the rule has one source. A pick of its own would be a second copy that can drift.
    assert not re.search(r"\b(distinct|limit|desc)\b", lowered), "the endpoint must not pick a head of its own"
    assert "current_pointer" not in lowered, "the endpoint must read the served head, not the raw pointer"
    assert "now()" not in lowered and "extract(" not in lowered, "the endpoint must not compute an age"
    # The endpoint unpacks the columns by position, so their order is part of the contract.
    select_list = lowered.split("select ", 1)[1].split(" from ")[0]
    assert [column.strip() for column in select_list.split(",")] == [
        "universe_id",
        "advanced_at",
        "age_hours",
        "freshness",
        "limit_hours",
        "staleness_reason",
        "availability",
    ]


def test_governed_pointers_report_freshness_and_availability(monkeypatch) -> None:
    """Verify `/health` reports per-universe `governed_pointers` freshness and availability."""
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _PointersOnly(SERVED_ROWS))
    pointers = TestClient(app).get("/health").json()["governed_pointers"]
    assert [(entry["universe_id"], entry["freshness"], entry["availability"]) for entry in pointers] == [
        ("universe:canary-us-2026-06-30", "stale", "unavailable"),
        ("universe:qqq-us-2026-06-30", "stale", "available"),
        ("universe:topt-us-2026-03-31", "fresh", "available"),
    ]


def test_a_head_list_never_runs_the_environments_read(monkeypatch) -> None:
    connection = _PointersOnly(SERVED_ROWS, environments=[(1,)])
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: connection)
    TestClient(app).get("/health")
    assert main.HEAD_ENVIRONMENTS_SQL not in connection.asked


def test_no_served_row_and_a_head_in_some_environment_reports_unknown(monkeypatch) -> None:
    """The identity row hides every head. An empty list would read as a database that never advanced."""
    _stub_healthy_checks(monkeypatch)
    connection = _PointersOnly([], environments=[(1,)])
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: connection)
    with TestClient(app) as client:
        payload = client.get("/health").json()
    assert payload["governed_pointers"] == "unknown"
    assert payload["status"] == "healthy"
    assert main.HEAD_ENVIRONMENTS_SQL in connection.asked


def test_no_served_row_and_no_head_anywhere_reports_an_empty_list(monkeypatch) -> None:
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _PointersOnly([], environments=[]))
    assert TestClient(app).get("/health").json()["governed_pointers"] == []


def test_an_unreadable_environments_view_reports_unknown_not_an_empty_list(monkeypatch) -> None:
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _PointersOnly([], environments=None))
    assert TestClient(app).get("/health").json()["governed_pointers"] == "unknown"


def test_unknown_governed_pointers_fails_closed_when_environments_exist(monkeypatch) -> None:
    """The marker `"unknown"` preserves fail-closed signal when heads exist in other environments."""
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _PointersOnly([], environments=[(1,)]))
    assert TestClient(app).get("/health").json()["governed_pointers"] == "unknown"


#: The real `psycopg.connect`, kept before any test replaces it. The patch of `health_of` calls it.
REAL_CONNECT = psycopg.connect


@pytest.fixture(scope="module")
def template_database() -> Iterator[str]:
    """A scratch database with the real chain and no head. Each test clones it. `template=None`:
    the shared database holds the rows that earlier tests committed."""
    with isolated_test_database("health", template=None) as db:
        yield db.name


#: Three heads of known age, for the universes the registry knows.
THREE_HEADS = (
    ("universe:topt-us-health", timedelta(days=4), None),
    ("universe:qqq-us-health", timedelta(days=1), None),
    ("universe:canary-us-health", timedelta(days=31), None),
)


@pytest.fixture
def clone(template_database: str) -> Iterator[Callable[..., str]]:
    """Make a database from the template, with committed heads and an identity row to order.

    A head is (universe, age, environment) or (universe, age, environment, sequence). An
    environment of None means the identity row's own. The sequence is 0 when it is not given.
    `identity` is "keep", "missing", or the environment name to store.
    """
    clones = ExitStack()

    def capture_run(connection: psycopg.Connection) -> str:
        digest = uuid.uuid4().hex * 2
        run_id = f"capture-run:{digest}"
        connection.execute(
            "insert into staging.evidence_nodes (node_id, kind, content_sha256, valid_from, "
            "transaction_time, recorded_at) values (%s, 'capture_run', %s, '2026-03-31', now(), now())",
            (run_id, digest),
        )
        return run_id

    def make(heads=(), identity: str = "keep") -> str:
        # The clone opens its admin connection here, before the test replaces `psycopg.connect`.
        database = clones.enter_context(clone_test_database(template_database, "health_clone"))
        with REAL_CONNECT(database) as connection:
            own = connection.execute("select environment from mart.environment_identity").fetchone()[0]
            for universe, age, environment, *rest in heads:
                sequence = rest[0] if rest else 0
                run_id = capture_run(connection)
                # A head above sequence 0 names a previous run, as a real advance does.
                previous = capture_run(connection) if sequence else None
                digest = uuid.uuid4().hex * 2
                connection.execute(
                    "insert into mart.current_pointer (pointer_id, content_sha256, environment, universe_id, "
                    "universe_version, factor_id, target_run_id, sequence, previous_run_id, advanced_at) "
                    "values (%s, %s, %s, %s, 'v1', 'f', %s, %s, %s, now() - %s)",
                    (
                        f"current-pointer:{digest}",
                        digest,
                        environment or own,
                        universe,
                        run_id,
                        sequence,
                        previous,
                        age,
                    ),
                )
            if identity == "missing":
                connection.execute("delete from mart.environment_identity")
            elif identity != "keep":
                connection.execute("update mart.environment_identity set environment = %s", (identity,))
            connection.commit()
        return str(database)

    with clones:
        yield make


def health_of(monkeypatch, database: str) -> dict:
    _stub_healthy_s3(monkeypatch)
    monkeypatch.setattr(main.settings, "mcp_bearer_token", SecretStr(MCP_TEST_TOKEN))
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: REAL_CONNECT(database))
    with TestClient(app) as client:
        return client.get("/health").json()


def test_health_ages_real_heads_through_the_real_served_head(monkeypatch, clone) -> None:
    """The endpoint, the real SQL and the real view together. A 4 day head reads stale. A 1 day
    head reads fresh. A 31 day head is withheld. Each uses its registry cadence."""
    payload = health_of(monkeypatch, clone(THREE_HEADS))
    by_universe = {entry["universe_id"]: entry for entry in payload["governed_pointers"]}
    assert set(by_universe) == {"universe:topt-us-health", "universe:qqq-us-health", "universe:canary-us-health"}
    assert payload["status"] == "healthy"
    topt, qqq, canary = (by_universe[f"universe:{name}-us-health"] for name in ("topt", "qqq", "canary"))
    assert (topt["freshness"], topt["availability"], topt["staleness_reason"], topt["limit_hours"]) == (
        "stale",
        "available",
        "older_than_3d",
        72,
    )
    assert topt["age_hours"] == pytest.approx(96.0, abs=0.2)
    assert (qqq["freshness"], qqq["availability"], qqq["staleness_reason"]) == ("fresh", "available", None)
    assert (canary["freshness"], canary["availability"], canary["staleness_reason"]) == (
        "stale",
        "unavailable",
        "older_than_30d",
    )
    assert json.dumps(payload)  # the whole answer stays JSON


def test_a_missing_identity_row_with_heads_present_reports_unknown(monkeypatch, clone) -> None:
    payload = health_of(monkeypatch, clone(THREE_HEADS, identity="missing"))
    assert payload["governed_pointers"] == "unknown"
    assert payload["status"] == "healthy"


def test_an_identity_that_matches_no_head_environment_reports_unknown(monkeypatch, clone) -> None:
    payload = health_of(monkeypatch, clone(THREE_HEADS, identity="somewhere-else"))
    assert payload["governed_pointers"] == "unknown"


def test_no_head_in_any_environment_reports_an_empty_list(monkeypatch, clone) -> None:
    assert health_of(monkeypatch, clone())["governed_pointers"] == []


def test_a_database_that_holds_two_environments_lists_only_the_one_it_serves(monkeypatch, clone) -> None:
    """Measured on Staging: the identity row says `staging` and the pointer view holds heads of
    both `production` and `staging`. The old query listed all of them."""
    heads = (
        ("universe:topt-us-health", timedelta(days=1), "staging"),
        ("universe:qqq-us-health", timedelta(days=1), "staging"),
        ("universe:topt-us-health", timedelta(days=9), "production"),
        ("universe:canary-us-health", timedelta(days=9), "production"),
    )
    payload = health_of(monkeypatch, clone(heads, identity="staging"))
    assert [entry["universe_id"] for entry in payload["governed_pointers"]] == [
        "universe:qqq-us-health",
        "universe:topt-us-health",
    ]
    assert {entry["freshness"] for entry in payload["governed_pointers"]} == {"fresh"}


#: The two QQQ heads that Production held on 2026-10-15 (#1320). The universe roll left the
#: 2026-06-30 version at sequence 36, 150 hours old. The 2026-09-30 version was at sequence 4.
QQQ_ROLL = (
    ("universe:qqq-us-2026-06-30", timedelta(hours=150), None, 36),
    ("universe:qqq-us-2026-09-30", timedelta(hours=6), None, 4),
)


def test_a_universe_roll_lists_one_qqq_pointer_and_the_freshness_check_passes(monkeypatch, clone) -> None:
    """#1320: the retired QQQ head made the Production freshness check fail every day from
    2026-10-09. The endpoint lists the live version only."""
    payload = health_of(monkeypatch, clone(QQQ_ROLL))
    assert [(entry["universe_id"], entry["freshness"]) for entry in payload["governed_pointers"]] == [
        ("universe:qqq-us-2026-09-30", "fresh")
    ]


def test_the_mcp_surface_keeps_tls_the_prefix_and_its_endpoint(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Three properties in one client, because they were traded for each other.

    On production `GET /api/mcp` answered

        307 -> http://truealpha.club/mcp/

    dropping TLS and the /api prefix in one hop, landing on app-web's 404.
    init.md principle 21 requires TLS on every non-local MCP endpoint and a
    client follows a 307.

    The first fix put the flags in the Dockerfile CMD, which infra2's compose
    overrides — it shipped as v0.0.26 and changed nothing. The second set
    FastAPI's `root_path`, which fixed the redirect and BROKE ROUTING: Starlette
    strips root_path while matching, Traefik had already stripped it, and
    staging's POST /api/mcp/ went 200 -> 404 while production stayed 200. A
    redirect pointing at a 404 is worse than the downgrade it replaced.

    So all three are asserted together, in one client: the session manager runs
    from the app lifespan and can only be started once per instance, which is
    why this is one test and not three.

    The request path is /mcp, not /api/mcp — Traefik strips the prefix before
    forwarding, and the redirect rebuilds it by hand.

    #42 adds the credential to the same lifespan: the endpoint answers 200 only to a
    request with the configured bearer token, and 401 with a Bearer challenge to an
    `initialize` or a `tools/call` without it or with a wrong one.
    """
    _stub_no_db_when_unarmed(monkeypatch)
    monkeypatch.setattr(main.settings, "mcp_bearer_token", SecretStr(MCP_TEST_TOKEN))
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }
    tools_call = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "panel_coverage", "arguments": {"request": {"node_key": "gppe_uniform_charge_v0"}}},
    }
    mcp_headers = {"Accept": "application/json, text/event-stream"}
    authorized = {**mcp_headers, "Authorization": f"Bearer {MCP_TEST_TOKEN}"}
    caplog.set_level("DEBUG")
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        # Absorbed from test_app_starts_with_the_mcp_mount_and_serves_health_under
        # _its_lifespan (#348): the MCP session manager is a module-level
        # singleton whose run() may be entered ONCE per instance, so two tests
        # each opening a lifespan fail on whichever runs second. Same client,
        # same assertion.
        assert client.get("/health").status_code == 200, (
            "the /mcp mount's session manager wiring broke app startup (#348)"
        )
        redirect = client.get("/mcp", follow_redirects=False, headers={"X-Forwarded-Proto": "https"})
        # All three, not one. This handler covered GET only and a slashless
        # POST answered 405 on staging; asserting POST alone would leave the
        # same hole one method over, which is the shape being fixed (review).
        slashless = {
            method: client.request(
                method,
                "/mcp",
                follow_redirects=False,
                headers={"Accept": "application/json, text/event-stream"},
            )
            for method in ("GET", "POST", "DELETE")
        }
        endpoint = client.post("/mcp/", headers=authorized, json=initialize)
        # #1437 acceptance 1: a valid token lists the tools in the session it opened.
        session = {"mcp-session-id": endpoint.headers.get("mcp-session-id", "")}
        client.post(
            "/mcp/", headers={**authorized, **session}, json={"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        listed = client.post(
            "/mcp/", headers={**authorized, **session}, json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
        )
        listed_without_token = client.post(
            "/mcp/", headers={**mcp_headers, **session}, json={"jsonrpc": "2.0", "id": 4, "method": "tools/list"}
        )
        refused = {
            "initialize without a credential": client.post("/mcp/", headers=mcp_headers, json=initialize),
            "tools/call without a credential": client.post("/mcp/", headers=mcp_headers, json=tools_call),
            "tools/call with a wrong token": client.post(
                "/mcp/", headers={**mcp_headers, "Authorization": "Bearer not-the-token"}, json=tools_call
            ),
            "GET without a credential": client.get("/mcp/", headers=mcp_headers),
        }
        untrusted = TestClient(app, client=("203.0.113.7", 50000)).get(
            "/health/", follow_redirects=False, headers={"X-Forwarded-Proto": "https"}
        )
        trusted_slash = client.get("/health/", follow_redirects=False, headers={"X-Forwarded-Proto": "https"})

    # Status first, and `.get`: a method the handler does not accept answers 405
    # with no Location, and indexing turned that into a KeyError traceback
    # instead of a sentence naming what broke.
    assert redirect.status_code == 307, f"GET without the trailing slash answers {redirect.status_code}"
    location = redirect.headers.get("location", "")
    # Path-only. Asserting "starts with https" would REQUIRE the absolute form,
    # which is what lets a forged Host choose the destination (review). A
    # relative Location keeps the client's scheme without naming one.
    assert "://" not in location, f"an absolute Location lets the Host header choose the destination: {location}"
    assert location == "/api/mcp/", f"redirect is not the routed path: {location}"
    for method, answer in slashless.items():
        assert answer.status_code == 307, (
            f"{method} without the trailing slash answers {answer.status_code}; the "
            f"streamable-HTTP transport POSTs its body, GETs the SSE stream and DELETEs the "
            f"session, so any one missing makes a client unreachable"
        )
        # `.get`, not `[...]`: a method the handler does not accept answers 405
        # with no Location at all, and indexing turned that into a KeyError
        # traceback instead of a sentence naming the method.
        assert answer.headers.get("location") == "/api/mcp/", (
            f"{method} redirects to {answer.headers.get('location')!r}, not '/api/mcp/'"
        )
    monkeypatch.setattr(main.settings, "routed_prefix", "/custom-gw")
    custom_redirect = client.get("/mcp", follow_redirects=False)
    assert custom_redirect.status_code == 307
    assert custom_redirect.headers.get("location") == "/custom-gw/mcp/"
    assert endpoint.status_code == 200, (
        f"the MCP endpoint answers {endpoint.status_code}; a redirect fix that breaks routing points clients at a 404"
    )
    assert session["mcp-session-id"], "initialize with the token opened no session"
    assert listed.status_code == 200 and '"strategy_rankings"' in listed.text, (
        f"tools/list with the token answers {listed.status_code}: {listed.text[:200]}"
    )
    # An open session is not a credential: without the token the same session gets 401.
    refused["tools/list in an open session without a credential"] = listed_without_token
    # #1437 acceptance 2: the token reaches no log line and no response body.
    answers = [endpoint, listed, *refused.values(), *slashless.values(), redirect]
    assert MCP_TEST_TOKEN not in caplog.text, "the MCP token appears in a log line"
    assert all(MCP_TEST_TOKEN not in answer.text for answer in answers), "the MCP token appears in a response body"
    for request, answer in refused.items():
        assert answer.status_code == 401, (
            f"{request} answers {answer.status_code}, not 401: the MCP route serves a caller "
            f"without the credential (init.md rule 21, #42)"
        )
        assert answer.headers.get("www-authenticate", "").startswith("Bearer "), (
            f"{request} carries no Bearer challenge, so a client cannot tell which credential to send"
        )
    # The redirect is identical for any peer now, so the trust boundary is
    # asserted where it remains observable: Starlette's own redirect_slashes
    # still builds an ABSOLUTE Location, so an unhandled trailing slash shows
    # what scheme the app believes it is serving.
    assert untrusted.headers["location"].startswith("http://"), (
        "an untrusted peer set the scheme — trusted_hosts is too wide"
    )
    # The negative alone proves nothing: with the middleware removed entirely
    # every peer gets http and the assertion above still passes. The positive is
    # what shows the boundary discriminates (found by red-proving it).
    assert trusted_slash.headers["location"].startswith("https://"), (
        "the proxy's X-Forwarded-Proto was ignored — ProxyHeadersMiddleware is not installed"
    )


def test_init_service_registers_only_health_with_extra(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """infra2_sdk.service.init_service provides only OpenAPI /health with health_extra."""
    _stub_no_db_when_unarmed(monkeypatch)
    _stub_healthy_checks(monkeypatch)
    with TestClient(app) as client:
        assert client.get("/livez").status_code == 404
        assert client.get("/readyz").status_code == 404

        health = client.get("/health")
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "healthy"
        assert body["service"] == "truealpha-llm-service"
        assert set(body) == TOP_LEVEL_KEYS

        api_health = client.get("/api/health")
        assert api_health.status_code == 200
        assert api_health.json() == body
        assert "/api/health" not in app.openapi()["paths"]


def test_health_caches_checks_for_five_seconds_and_expires_after(
    monkeypatch: pytest.MonkeyPatch, health_clock: list[float]
) -> None:
    calls = 0

    def _counting_extra() -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {
            "data_engine_git_sha": f"sha-{calls}",
            "data_engine_image_digest": "unknown",
            "governed_pointers": [],
            "nightly_verdicts": [],
        }

    _stub_healthy_checks(monkeypatch)
    monkeypatch.setattr(
        main,
        "_data_engine_facts",
        lambda: (
            _counting_extra()["data_engine_git_sha"],
            "unknown",
            [],
            [],
        ),
    )
    with TestClient(app) as client:
        first = client.get("/health").json()
        health_clock[0] += 4.0
        second = client.get("/health").json()
        assert first["data_engine_git_sha"] == second["data_engine_git_sha"] == "sha-1"
        assert calls == 1

        health_clock[0] += 2.0
        third = client.get("/health").json()
        assert third["data_engine_git_sha"] == "sha-2"
        assert calls == 2


def test_health_redacts_internal_hosts_and_passwords_from_public_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        main.settings,
        "database_url",
        "postgresql://app_service_login:SuperSecret99@internal-db.priv:55432/truealpha",
    )
    monkeypatch.setattr(main.settings, "s3_endpoint", "http://rustfs.internal:9000")
    monkeypatch.setattr(main.settings, "s3_access_key", "key-secret")
    monkeypatch.setattr(main.settings, "s3_secret_key", SecretStr("secret-value"))

    def _fail_connect(*_a: object, **_k: object) -> object:
        raise psycopg.OperationalError(
            "connection failed to internal-db.priv:55432 for postgresql://app_service_login:SuperSecret99@internal-db.priv:55432/truealpha"
        )

    monkeypatch.setattr(psycopg, "connect", _fail_connect)
    monkeypatch.setattr(
        "infra2_sdk.storage.S3.probe",
        lambda self, **_kw: (_ for _ in ()).throw(RuntimeError("http://rustfs.internal:9000 refused")),
    )
    resp = TestClient(app).get("/health")
    assert resp.status_code == 200
    raw = resp.text
    for sensitive in ("SuperSecret99", "internal-db.priv", "rustfs.internal", "secret-value"):
        assert sensitive not in raw
    payload = resp.json()
    assert payload["status"] == "degraded"
    assert all(entry["detail"] == "failed" for entry in payload["checks"].values())


def test_mcp_health_check_requires_token_and_verifies_bearer_and_readonly_tokens(
    monkeypatch: pytest.MonkeyPatch, health_clock: list[float]
) -> None:
    _stub_no_db_when_unarmed(monkeypatch)
    _stub_healthy_checks(monkeypatch)
    monkeypatch.setattr(main.settings, "mcp_bearer_token", None)
    monkeypatch.setattr(main.settings, "mcp_readonly_token", None)
    with TestClient(app) as client:
        unconfigured = client.get("/health").json()
        assert unconfigured["checks"]["mcp"]["ok"] is False
        assert unconfigured["status"] == "degraded"

        health_clock[0] += 10.0
        monkeypatch.setattr(main.settings, "mcp_bearer_token", SecretStr(MCP_TEST_TOKEN))
        monkeypatch.setattr(main.settings, "mcp_readonly_token", SecretStr("readonly-test-token"))
        configured = client.get("/health").json()
        assert configured["checks"]["mcp"] == {
            "ok": True,
            "detail": "ok",
            "duration_ms": configured["checks"]["mcp"]["duration_ms"],
            "critical": False,
        }
        assert configured["status"] == "healthy"
