"""Domain 5 (`system`) OpenAPI probes and MCP mount boundary behavioral tests."""

from __future__ import annotations

import warnings
from typing import Any

import pytest
from fastapi.testclient import TestClient
from llm_service import main as main_mod
from llm_service.main import app

pytestmark = pytest.mark.contract


def test_system_probes_and_openapi_surface(monkeypatch: pytest.MonkeyPatch) -> None:
    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("error")
        app.openapi_schema = None
        schema = app.openapi()
    assert captured == []
    paths = schema["paths"]
    assert "/api/v1/admin/head-rollback" in paths
    assert paths
    op_ids = [
        op["operationId"]
        for methods in paths.values()
        for method, op in methods.items()
        if method in {"get", "post", "put", "delete", "patch"} and isinstance(op, dict)
    ]
    assert op_ids and len(op_ids) == len(set(op_ids))
    assert paths["/health"]["get"]["tags"] == ["system"]
    assert paths["/health"]["get"]["operationId"] == "system_health"
    assert "/livez" not in paths
    assert "/readyz" not in paths

    import psycopg

    monkeypatch.setattr(main_mod, "_data_engine_facts", lambda: ("unknown", "unknown", "unknown", "unknown"))
    monkeypatch.setattr(
        psycopg,
        "connect",
        lambda *_a, **_k: (_ for _ in ()).throw(psycopg.OperationalError("no database in contract test")),
    )
    client = TestClient(app)
    assert client.get("/health").status_code == 200
    assert client.get("/livez").status_code == 404
    assert client.get("/readyz").status_code == 404
    mcp_redirect = client.get("/mcp", follow_redirects=False)
    assert mcp_redirect.status_code == 307 and mcp_redirect.headers["location"] == "/api/mcp/"
    assert client.get("/mcp/", follow_redirects=False).status_code == 401


def test_system_config_uses_app_service_login_and_manifest_matches() -> None:
    import json
    from pathlib import Path

    from llm_service.config import Settings

    db_extra = Settings.model_fields["database_url"].json_schema_extra
    assert isinstance(db_extra, dict)
    assert db_extra.get("group") == "postgres"
    assert db_extra.get("sensitive") is True

    mig_extra = Settings.model_fields["migrations_database_url"].json_schema_extra
    assert isinstance(mig_extra, dict)
    assert mig_extra.get("group") == "postgres"
    assert mig_extra.get("sensitive") is True
    assert mig_extra.get("empty_ok") is True

    manifest = json.loads(
        (Path(__file__).resolve().parents[2] / "required-env.generated.json").read_text(encoding="utf-8")
    )
    assert manifest["contract_version"] == 3
    fields_by_env = {f["env"]: f for f in manifest["fields"]}
    assert "DATABASE_URL" in fields_by_env
    assert fields_by_env["MIGRATIONS_DATABASE_URL"]["sensitive"] is True
    assert fields_by_env["MIGRATIONS_DATABASE_URL"]["empty_ok"] is True
    assert "BACKUP_MANIFEST_PATH" not in fields_by_env
    assert "RESTORE_REHEARSAL_STATUS_PATH" not in fields_by_env
    for browser_var in (
        "NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT",
        "NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT",
        "NEXT_PUBLIC_GIT_SHA",
        "OPENPANEL_CLIENT_ID",
        "OPENPANEL_API_URL",
        "OPENPANEL_ENVIRONMENT",
        "OPENPANEL_SCRIPT_URL",
    ):
        assert browser_var not in fields_by_env
    for otel_var in (
        "OTEL_SERVICE_NAME",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_RESOURCE_ATTRIBUTES",
        "OTEL_SDK_DISABLED",
        "OTEL_TRACES_SAMPLER",
        "OTEL_TRACES_SAMPLER_ARG",
        "OTEL_METRIC_EXPORT_INTERVAL",
    ):
        assert otel_var in fields_by_env


def test_data_engine_facts_avoids_staging_and_does_not_swallow_bugs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import psycopg

    # 1. Unexpected non-psycopg bugs must surface instead of being silenced by `except Exception: pass`.
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("unexpected_bug")))
    with pytest.raises(RuntimeError, match="unexpected_bug"):
        main_mod._data_engine_facts()

    # 2. DB connectivity error degrades `/health` honestly without leaking password in logs.
    monkeypatch.setattr(
        main_mod.settings,
        "database_url",
        "postgresql://app_service_login:SuperSecret99@db:5432/truealpha",
    )
    monkeypatch.setattr(
        psycopg,
        "connect",
        lambda *_a, **_k: (_ for _ in ()).throw(
            psycopg.OperationalError("failed: postgresql://app_service_login:SuperSecret99@db:5432/truealpha")
        ),
    )
    caplog.set_level("WARNING")
    facts = main_mod._data_engine_facts()
    assert facts == ("unknown", "unknown", "unknown", "unknown")
    assert "SuperSecret99" not in caplog.text

    # 3. Normal query path never reads staging.*, and degraded query keeps app_ops_reader role via savepoint.
    executed_sql: list[str] = []
    savepoints = {"entered": 0, "rolled_back": 0}

    class _FakeRows:
        def fetchone(self) -> None:
            return None

        def fetchall(self) -> list[Any]:
            return []

    class _FakeSavepoint:
        def __enter__(self) -> _FakeSavepoint:
            savepoints["entered"] += 1
            return self

        def __exit__(self, exc_type: Any, *_a: Any) -> bool:
            if exc_type is not None:
                savepoints["rolled_back"] += 1
            return False

    class _FakeCur:
        def __init__(self, conn: _FakeConn) -> None:
            self.connection = conn

        def __enter__(self) -> _FakeCur:
            return self

        def __exit__(self, *_a: Any) -> bool:
            return False

        def execute(self, sql: str, *_a: Any) -> _FakeCur:
            executed_sql.append(sql)
            return self

        def fetchone(self) -> None:
            return None

        def fetchall(self) -> list[Any]:
            return []

    class _FakeConn:
        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(self, *_a: Any) -> bool:
            return False

        def cursor(self) -> _FakeCur:
            return _FakeCur(self)

        def transaction(self) -> _FakeSavepoint:
            return _FakeSavepoint()

        def rollback(self) -> None:
            return None

    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _FakeConn())
    main_mod._data_engine_facts()
    assert ("set local role app_ops_reader") in executed_sql
    assert savepoints["entered"] == 3 and savepoints["rolled_back"] == 0
    assert executed_sql and not any("staging." in q for q in executed_sql)

    # 4. If the first health fact fails with UndefinedTable, savepoint rolls back and later queries still run.
    class _FirstFailsCur(_FakeCur):
        def execute(self, sql: str, *_a: Any) -> _FirstFailsCur:
            executed_sql.append(sql)
            if "ops.data_engine_identity" in sql:
                raise psycopg.errors.UndefinedTable("missing identity table")
            return self

    class _FirstFailsConn(_FakeConn):
        def cursor(self) -> _FakeCur:
            return _FirstFailsCur(self)

    executed_sql.clear()
    savepoints["entered"] = savepoints["rolled_back"] = 0
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _FirstFailsConn())
    sha, digest, ptr, vrd = main_mod._data_engine_facts()
    assert (sha, digest, ptr, vrd) == ("unknown", "unknown", [], [])
    assert savepoints == {"entered": 3, "rolled_back": 1}
    assert any("from mart.served_head" in q for q in executed_sql)
    assert any("from ops.nightly_verdicts" in q for q in executed_sql)


def test_psycopg_errors_in_mcp_entities_are_redacted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    import psycopg
    from llm_service.mcp import entities as entities_mod
    from llm_service.mcp.entities import _injected_module_row
    from mcp.server.fastmcp.exceptions import ToolError
    from truealpha_runtime.issuer_modules_mart import AnalystRatings

    secret_dsn = "postgresql://app_user:top-secret-pg-pass@pg.internal:5432/truealpha"
    monkeypatch.setattr(entities_mod.settings, "database_url", secret_dsn)

    def _boom_reader(_issuer_id: str) -> AnalystRatings | None:
        raise psycopg.OperationalError(f"connection failed to {secret_dsn} detail top-secret-pg-pass")

    caplog.set_level(logging.ERROR)
    with pytest.raises(ToolError):
        _injected_module_row(_boom_reader, AnalystRatings, "analyst_ratings", "iss_1", "entities_analyst_ratings")
    assert "top-secret-pg-pass" not in caplog.text
    assert "://pg.internal:5432/truealpha" in caplog.text
    assert "[REDACTED]" in caplog.text
