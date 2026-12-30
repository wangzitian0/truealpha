"""Provide LLM orchestration and MCP transport service."""

import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.routing import APIRoute
from infra2_sdk.config import EnvironmentManifest, assert_env
from infra2_sdk.service import ProbeResult, init_service, serve
from pydantic import SecretStr
from starlette.types import ASGIApp, Receive, Scope, Send
from truealpha_contracts.environment_contract import load_environment_contract
from truealpha_runtime.checks import GraphStoreCheck, redact_postgres_exception, redact_s3_exception
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from llm_service.api.v1 import admin, auth, entities, library, panel, strategy
from llm_service.config import Settings, settings
from llm_service.mcp import build_mcp_server
from llm_service.mcp_auth import BearerTokenGate
from llm_service.services._db import close_object_storage_check, close_pools, get_object_storage_check, with_ops_reader
from llm_service.services.library_service import close_s3_client
from llm_service.services.walk_accounts import ensure_walk_accounts

logger = logging.getLogger(__name__)

ENV_MANIFEST_PATH = Path("apps/llm-service/required-env.generated.json")
TRUSTED_PROXIES = ("127.0.0.1", "::1")
NIGHTLY_VERDICTS_SQL = (
    "select distinct on (check_name) check_name, ran_at, ok, summary, "
    "max(ran_at) filter (where ok is true) over (partition by check_name) as last_ok_at "
    "from ops.nightly_verdicts order by check_name, ran_at desc, recorded_at desc"
)
GOVERNED_POINTERS_SQL = (
    "select universe_id, advanced_at, age_hours, freshness, limit_hours, staleness_reason, availability "
    "from mart.served_head order by universe_id"
)
HEAD_ENVIRONMENTS_SQL = "select 1 from mart.served_head_environments limit 1"

_SYSTEM_PROBES: dict[str, str] = {
    "/health": "system_health",
}


class _McpRuntime:
    """Host FastMCP Streamable HTTP inside FastAPI's ASGI lifespan without eager import side effects."""

    def __init__(self) -> None:
        self._http_app: ASGIApp | None = None

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        server = build_mcp_server()
        self._http_app = server.streamable_http_app()
        try:
            async with server.session_manager.run():
                yield
        finally:
            self._http_app = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._http_app is None:
            resp = JSONResponse({"error": "mcp_unavailable"}, status_code=503)
            await resp(scope, receive, send)
            return
        await self._http_app(scope, receive, send)


_mcp_runtime = _McpRuntime()


def refuse_to_boot_on_a_missing_environment() -> None:
    assert_env(ENV_MANIFEST_PATH, tier=settings.environment_tier)


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    refuse_to_boot_on_a_missing_environment()
    if written := ensure_walk_accounts(settings):
        logger.info("wrote %d Preview walk accounts", written)
    try:
        async with _mcp_runtime.lifespan():
            yield
    finally:
        close_object_storage_check()
        close_s3_client()
        close_pools()


app = FastAPI(title="truealpha-llm-service", lifespan=_lifespan)
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=list(TRUSTED_PROXIES))


@app.exception_handler(BotoCoreError)
@app.exception_handler(ClientError)
async def _object_storage_unavailable_handler(_request: Request, exc: Exception) -> JSONResponse:
    logger.warning("object storage unavailable on request: %s", redact_s3_exception(exc, settings))
    return JSONResponse(status_code=503, content={"detail": "object_storage_unavailable"})


@app.api_route("/mcp", methods=["GET", "POST", "DELETE"], include_in_schema=False)
def mcp_slash(request: Request) -> RedirectResponse:
    del request
    prefix = settings.routed_prefix.rstrip("/")
    return RedirectResponse(f"{prefix}/mcp/", status_code=307)


app.mount(
    "/mcp",
    BearerTokenGate(
        _mcp_runtime,
        expected_token=lambda: settings.mcp_bearer_token,
        readonly_token=lambda: settings.mcp_readonly_token,
    ),
)


def _read_health_fact(cursor: Any, query: str, transform: Any, default: Any) -> Any:
    import psycopg

    degraded_errors = (
        psycopg.OperationalError,
        psycopg.errors.UndefinedTable,
        psycopg.errors.UndefinedColumn,
        psycopg.errors.InsufficientPrivilege,
    )
    conn = getattr(cursor, "connection", None)
    tx = conn.transaction() if conn is not None and hasattr(conn, "transaction") else nullcontext()
    try:
        with tx:
            cursor.execute(query)
            return transform(cursor)
    except degraded_errors as exc:
        logger.warning(
            "health mart fact degraded: %s",
            redact_postgres_exception(
                exc,
                database_url=settings.database_url,
                connect_timeout_seconds=settings.database_connect_timeout_seconds,
            ),
        )
        if conn is not None and not hasattr(conn, "transaction") and hasattr(conn, "rollback"):
            conn.rollback()
        return default


def _identity(cursor: Any) -> tuple[str, str]:
    row = cursor.fetchone()
    if row is None:
        return "unknown", "unknown"
    git_sha = row["git_sha"] if isinstance(row, dict) else row[0]
    image_digest = row["image_digest"] if isinstance(row, dict) else row[1]
    return str(git_sha or "unknown"), str(image_digest or "unknown")


def _served_pointers(cursor: Any, contract: Any) -> list[dict[str, Any]] | str:
    rows = cursor.fetchall()
    if not rows:
        cursor.execute(HEAD_ENVIRONMENTS_SQL)
        if cursor.fetchone() is not None:
            return "unknown"
    out: list[dict[str, Any]] = []
    for row in rows:
        universe_id, advanced_at, age_hours, freshness, limit_hours, reason, availability = (
            (
                row["universe_id"],
                row["advanced_at"],
                row["age_hours"],
                row["freshness"],
                row["limit_hours"],
                row["staleness_reason"],
                row["availability"],
            )
            if isinstance(row, dict)
            else row
        )
        if contract.is_head_scheduled(str(universe_id), settings.environment):
            out.append(
                {
                    "universe_id": str(universe_id),
                    "advanced_at": advanced_at.isoformat(),
                    "age_hours": round(float(age_hours), 1),
                    "freshness": str(freshness),
                    "limit_hours": int(limit_hours),
                    "staleness_reason": None if reason is None else str(reason),
                    "availability": str(availability),
                }
            )
    return out


def _verdict_spec(contract: Any, check: str) -> Any:
    prefix, at, _ = check.partition("@")
    nv = contract.nightly_verdicts
    return nv.per_universe.get(prefix) if at else nv.checks.get(prefix)


def _nightly_verdicts(cursor: Any, contract: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in cursor.fetchall():
        if isinstance(row, dict):
            check, ran_at, ok, summary = row["check_name"], row["ran_at"], row["ok"], row["summary"]
            last_ok_at = row.get("last_ok_at")
        elif len(row) >= 5:
            check, ran_at, ok, summary, last_ok_at = row[:5]
        else:
            check, ran_at, ok, summary = row[:4]
            last_ok_at = ran_at if ok is True else None
        check_name = str(check)
        if contract.expects_verdict(check_name, settings.environment):
            spec = _verdict_spec(contract, check_name)
            entry: dict[str, Any] = {
                "check": check_name,
                "ran_at": ran_at.isoformat(),
                "ok": None if ok is None else bool(ok),
                "summary": str(summary),
                "last_ok_at": None if last_ok_at is None else last_ok_at.isoformat(),
            }
            if spec is not None:
                entry["kind"] = spec.kind
                entry["max_age_hours"] = spec.cadence_hours * 2
            out.append(entry)
    return out


def _data_engine_facts() -> tuple[str, str, list[dict[str, Any]] | str, list[dict[str, Any]] | str]:
    import psycopg

    git_sha, image_digest = "unknown", "unknown"
    pointers: list[dict[str, Any]] | str = "unknown"
    verdicts: list[dict[str, Any]] | str = "unknown"
    contract = load_environment_contract()
    degraded_errors = (
        psycopg.OperationalError,
        psycopg.errors.UndefinedTable,
        psycopg.errors.InsufficientPrivilege,
    )
    try:

        def _collect(cur: Any) -> tuple[str, str, list[dict[str, Any]] | str, list[dict[str, Any]] | str]:
            sha, digest = _read_health_fact(
                cur,
                "select git_sha, image_digest from ops.data_engine_identity order by created_at desc limit 1",
                _identity,
                ("unknown", "unknown"),
            )
            ptr = _read_health_fact(cur, GOVERNED_POINTERS_SQL, lambda c: _served_pointers(c, contract), "unknown")
            vrd = _read_health_fact(cur, NIGHTLY_VERDICTS_SQL, lambda c: _nightly_verdicts(c, contract), "unknown")
            return sha, digest, ptr, vrd

        git_sha, image_digest, pointers, verdicts = with_ops_reader(
            _collect,
            statement_timeout="1500ms",
            connect_timeout=2,
            pool_timeout=1.5,
        )
    except degraded_errors as exc:
        logger.warning(
            "health database unavailable: %s",
            redact_postgres_exception(
                exc,
                database_url=settings.database_url,
                connect_timeout_seconds=settings.database_connect_timeout_seconds,
            ),
        )
    return git_sha, image_digest, pointers, verdicts


def _expected_critical_verdicts(contract: Any) -> list[str]:
    names = [name for name, spec in contract.nightly_verdicts.checks.items() if spec.kind == "critical"]
    for universe_key in contract.scheduled_universes(settings.environment):
        lane = contract.record(universe_key).lane_name
        for check_name, spec in contract.nightly_verdicts.per_universe.items():
            if spec.kind == "critical":
                names.append(f"{check_name}@{lane}")
    return sorted(names)


def _generic_verdicts(
    nightly_verdicts: list[dict[str, Any]] | str,
    contract: Any,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Project ``nightly_verdicts`` onto SDK ``HealthVerdict`` entries (#454)."""
    if not isinstance(nightly_verdicts, list):
        return [{"name": "nightly_verdicts", "ok": None, "critical": True, "detail": "unknown"}]
    current = now or datetime.now(UTC)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in nightly_verdicts:
        name = str(entry["check"])
        seen.add(name)
        spec = _verdict_spec(contract, name)
        critical = entry.get("kind") == "critical" if "kind" in entry else (spec is not None and spec.kind == "critical")
        raw_ok = entry.get("ok")
        ok: bool | None = None if raw_ok is None else bool(raw_ok)
        detail: str | None = None
        max_age_hours = entry.get("max_age_hours")
        if max_age_hours is None and spec is not None:
            max_age_hours = spec.cadence_hours * 2
        ran_at_raw = entry.get("ran_at")
        if max_age_hours is not None and ran_at_raw:
            try:
                ran_at = datetime.fromisoformat(str(ran_at_raw))
                if ran_at.tzinfo is None:
                    ran_at = ran_at.replace(tzinfo=UTC)
                age_hours = (current - ran_at).total_seconds() / 3600.0
                if age_hours > float(max_age_hours):
                    ok = False
                    detail = "stale"
            except ValueError:
                ok = False
                detail = "stale"
        item: dict[str, Any] = {"name": name, "ok": ok, "critical": critical}
        if detail is not None:
            item["detail"] = detail
        out.append(item)
    for missing_name in _expected_critical_verdicts(contract):
        if missing_name not in seen:
            out.append({"name": missing_name, "ok": None, "critical": True, "detail": "missing"})
    return out


def _data_engine_health_extra() -> dict[str, Any]:
    git_sha, image_digest, pointers, verdicts = _data_engine_facts()
    contract = load_environment_contract()
    return {
        "data_engine_git_sha": git_sha,
        "data_engine_image_digest": image_digest,
        "governed_pointers": pointers,
        "nightly_verdicts": verdicts,
        "verdicts": _generic_verdicts(verdicts, contract),
    }


def _secret_value(raw: object) -> str:
    if isinstance(raw, SecretStr):
        return raw.get_secret_value()
    return str(raw or "")


def _parse_mcp_jsonrpc(resp: httpx.Response) -> dict[str, Any] | None:
    content_type = resp.headers.get("content-type", "").lower()
    if "text/event-stream" in content_type:
        for line in resp.text.splitlines():
            if not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and ("result" in parsed or "error" in parsed):
                return parsed
        return None
    try:
        parsed = resp.json()
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


async def _check_mcp() -> ProbeResult:
    """Verify the mounted `/mcp/` route enforces Bearer auth and serves initialized `tools/list`."""
    started = time.perf_counter()

    def _elapsed() -> float:
        return (time.perf_counter() - started) * 1000.0

    tokens = [
        t
        for t in (
            _secret_value(getattr(settings, "mcp_readonly_token", "")),
            _secret_value(getattr(settings, "mcp_bearer_token", "")),
        )
        if t
    ]
    if not tokens:
        return ProbeResult(name="mcp", ok=False, detail="mcp bearer token unconfigured", duration_ms=_elapsed())

    mcp_headers = {"Accept": "application/json, text/event-stream"}
    init_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "health-probe", "version": "1"},
        },
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 50000)),
        base_url="http://127.0.0.1",
        timeout=2.0,
    ) as client:
        unauth = await client.post("/mcp/", headers=mcp_headers, json=init_body)
        if unauth.status_code != 401:
            return ProbeResult(
                name="mcp",
                ok=False,
                detail=f"unauthenticated /mcp/ answered {unauth.status_code}, expected 401",
                duration_ms=_elapsed(),
            )
        for token in tokens:
            auth_headers = {**mcp_headers, "Authorization": f"Bearer {token}"}
            session_id = ""
            try:
                init_resp = await client.post("/mcp/", headers=auth_headers, json=init_body)
                if init_resp.status_code != 200:
                    return ProbeResult(
                        name="mcp",
                        ok=False,
                        detail=f"mcp initialize answered {init_resp.status_code}",
                        duration_ms=_elapsed(),
                    )
                session_id = init_resp.headers.get("mcp-session-id", "")
                session_headers = {**auth_headers, **({"mcp-session-id": session_id} if session_id else {})}
                notif_resp = await client.post(
                    "/mcp/",
                    headers=session_headers,
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                )
                if notif_resp.status_code >= 400:
                    return ProbeResult(
                        name="mcp",
                        ok=False,
                        detail=f"mcp notifications/initialized answered {notif_resp.status_code}",
                        duration_ms=_elapsed(),
                    )
                list_resp = await client.post(
                    "/mcp/",
                    headers=session_headers,
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                )
                if list_resp.status_code != 200:
                    return ProbeResult(
                        name="mcp",
                        ok=False,
                        detail=f"mcp tools/list answered {list_resp.status_code}",
                        duration_ms=_elapsed(),
                    )
                payload = _parse_mcp_jsonrpc(list_resp)
                tools = (payload.get("result") or {}).get("tools") if payload else None
                if not isinstance(tools, list) or len(tools) == 0:
                    return ProbeResult(
                        name="mcp",
                        ok=False,
                        detail="mcp tools/list returned empty tools list",
                        duration_ms=_elapsed(),
                    )
            finally:
                if session_id:
                    with contextlib.suppress(Exception):
                        await client.delete("/mcp/", headers={**auth_headers, "mcp-session-id": session_id})
    return ProbeResult(name="mcp", ok=True, detail="ok", duration_ms=_elapsed())


app.include_router(panel.router)
app.include_router(strategy.router)
app.include_router(entities.router)
app.include_router(library.router)
app.include_router(auth.router)
app.include_router(admin.router)

init_service(
    app,
    "truealpha-llm-service",
    manifest=EnvironmentManifest.from_model(
        Settings,
        source="apps/llm-service",
        include_shared_env=("runtime_identity",),
    ),
    checks={
        "database": lambda: settings.to_postgres(
            connect_timeout=min(float(settings.database_connect_timeout_seconds), 2.0),
            statement_timeout=1.5,
            pool_timeout=1.5,
        ).probe(name="database", pooled=True),
        "graph_store": GraphStoreCheck(settings, role="app_ops_reader"),
        "mcp": _check_mcp,
        "object_storage": get_object_storage_check(settings),
    },
    health_extra=_data_engine_health_extra,
    check_timeout_seconds=3.0,
    cache_seconds=5.0,
)

for route in app.routes:
    if isinstance(route, APIRoute) and route.path in _SYSTEM_PROBES:
        route.tags = ["system"]
        route.operation_id = _SYSTEM_PROBES[route.path]
app.openapi_schema = None


if __name__ == "__main__":  # pragma: no cover
    serve(app, timeout_keep_alive=120)
