"""Counterfactual auth SSOT & fail-closed matrix tests (CF-1, CF-2, #1998)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import bcrypt
import pytest
from fastapi.testclient import TestClient
from llm_service import main as main_mod
from llm_service.config import Settings
from llm_service.main import app
from llm_service.mcp_auth import bind_mcp_principal_kind
from llm_service.mcp_server import _TOOL_POLICIES, build_mcp_server
from llm_service.services import auth_service, library_service, strategy_service
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import SecretStr
from truealpha_runtime.access import AuthenticationMethod, PrincipalKind

pytestmark = pytest.mark.gate

_PUBLIC_ALLOWLIST: set[tuple[str, str]] = {
    ("GET", "/health"),
    ("GET", "/livez"),
    ("GET", "/readyz"),
    ("GET", "/openapi.json"),
    ("GET", "/docs"),
    ("GET", "/docs/oauth2-redirect"),
    ("GET", "/redoc"),
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/logout"),
    ("GET", "/api/v1/auth/session"),
}

_PATH_PARAM_RE = re.compile(r"\{([^}:]+)(?::[^}]+)?\}")


def _iter_api_routes(routes: Any, prefix: str = "") -> Iterator[tuple[str, str]]:
    for route in routes:
        if hasattr(route, "original_router"):
            ctx_prefix = getattr(getattr(route, "include_context", None), "prefix", "")
            yield from _iter_api_routes(route.original_router.routes, f"{prefix}{ctx_prefix}")
            continue
        path = getattr(route, "path", None)
        if not path:
            continue
        methods = getattr(route, "methods", None) or set()
        for method in sorted(methods):
            if method in {"HEAD", "OPTIONS"}:
                continue
            yield method, f"{prefix}{path}"


def _materialize_path(path: str) -> str:
    return _PATH_PARAM_RE.sub("sample-id", path)


def test_cf1_every_non_public_route_and_mcp_rejects_unauthenticated_callers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CF-1a: Live exhaustive sweep proves zero non-public HTTP or MCP routes pass without credentials."""
    discovered = sorted(set(_iter_api_routes(app.routes)))
    assert any(path.startswith("/api/v1/strategy/") for _, path in discovered), "router discovery empty"

    monkeypatch.setattr(main_mod, "refuse_to_boot_on_a_missing_environment", lambda: None)
    monkeypatch.setattr(main_mod.settings, "mcp_bearer_token", SecretStr("cf1-admin-token"))
    monkeypatch.setattr(main_mod.settings, "mcp_readonly_token", SecretStr("cf1-readonly-token"))

    protected_routes = [
        (method, path) for method, path in discovered if (method, path) not in _PUBLIC_ALLOWLIST and path != "/mcp"
    ]
    assert len(protected_routes) >= 24

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        for method, path in protected_routes:
            target = _materialize_path(path)
            resp = client.request(method, target)
            assert resp.status_code == 401, f"{method} {target} returned {resp.status_code}, expected 401"

        mcp_unauth = client.post(
            "/mcp/",
            headers={"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert mcp_unauth.status_code == 401

    spec = app.openapi()
    schemes = spec.get("components", {}).get("securitySchemes", {})
    assert {"HTTPBearer", "APIKeyCookie"} <= set(schemes)
    for path, methods in spec["paths"].items():
        for method, op in methods.items():
            key = (method.upper(), path)
            if key in _PUBLIC_ALLOWLIST and path != "/api/v1/auth/session":
                continue
            assert op.get("security"), f"missing OpenAPI security declaration on {method.upper()} {path}"


def test_cf1_bearer_precedence_duplicate_auth_and_xff_rate_limit_immunity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CF-1b/c: Valid bearer beats stale cookie, duplicate Authorization fails, and XFF cannot bypass 429."""
    test_settings = Settings(
        _env_file=None,
        environment="staging",
        secret_key=SecretStr("cf1-signing-secret-minimum-32-chars-ok"),
        mcp_bearer_token=SecretStr("cf1-admin-bearer"),
        mcp_readonly_token=SecretStr("cf1-ro-bearer"),
    )
    monkeypatch.setattr(auth_service, "settings", test_settings)
    pw_hash = bcrypt.hashpw(b"RightPassword123", bcrypt.gensalt(rounds=4)).decode("ascii")
    monkeypatch.setattr(
        auth_service,
        "_lookup_credential_by_email",
        lambda email: ("principal:1", "tenant:1", "member", pw_hash) if email == "member@example.com" else None,
    )
    monkeypatch.setattr(auth_service, "login_rate_limiter", auth_service.LoginRateLimiter(3, 60))

    # Valid admin bearer MUST beat an invalid/stale session cookie.
    client = TestClient(app, base_url="https://testserver")
    client.cookies.set(auth_service.SESSION_COOKIE_NAME, "stale-invalid-jwt")
    sess = client.get("/api/v1/auth/session", headers={"Authorization": "Bearer cf1-admin-bearer"})
    assert sess.status_code == 200
    assert sess.json() == {
        "authenticated": True,
        "principal_id": auth_service.MCP_OWNER_PRINCIPAL_ID,
        "tenant_id": auth_service.MCP_SERVICE_TENANT_ID,
        "principal_kind": "administrator",
    }

    # Resolved AccessContext from delegated MCP bearer preserves DELEGATED_MCP method.
    resolved = auth_service.resolve_principal_from_token("stale-cookie", bearer_token="cf1-admin-bearer")
    assert resolved is not None
    ctx = auth_service.access_context_for(resolved)
    assert ctx.authentication_method is AuthenticationMethod.DELEGATED_MCP
    assert ctx.principal_kind is PrincipalKind.ADMINISTRATOR

    # Duplicate Authorization headers must fail closed even when a valid session cookie is absent.
    dup = client.get(
        "/api/v1/auth/session",
        headers=[("authorization", "Bearer cf1-admin-bearer"), ("authorization", "Bearer cf1-admin-bearer")],
    )
    assert dup.status_code == 200
    assert dup.json()["authenticated"] is False

    # Rotating X-Forwarded-For headers from untrusted client must still trigger 429 on 4th attempt.
    client.cookies.clear()
    for idx in range(3):
        attempt = client.post(
            "/api/v1/auth/login",
            json={"email": "member@example.com", "password": "wrong"},
            headers={"X-Forwarded-For": f"10.0.0.{idx + 1}"},
        )
        assert attempt.status_code == 401
    blocked = client.post(
        "/api/v1/auth/login",
        json={"email": "member@example.com", "password": "wrong"},
        headers={"X-Forwarded-For": "10.0.0.99"},
    )
    assert blocked.status_code == 429

    # Bounded eviction protects LoginRateLimiter from IP flood memory exhaustion.
    bounded = auth_service.LoginRateLimiter(max_attempts=5, window_seconds=60, max_keys=50)
    for idx in range(200):
        bounded.attempt(f"198.51.100.{idx}")
    assert len(bounded._buckets) <= 50


@pytest.mark.anyio
async def test_cf2_mcp_tool_policy_completeness_and_zero_write_readonly_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CF-2: Every MCP tool declares ToolAnnotations; unbound raises; MEMBER cannot invoke admin/write tools."""
    server = build_mcp_server()
    tools = await server.list_tools()
    registered = {t.name for t in tools}
    assert registered == set(_TOOL_POLICIES), f"policy/tool mismatch: {registered ^ set(_TOOL_POLICIES)}"
    for tool in tools:
        assert tool.annotations is not None, f"missing ToolAnnotations on {tool.name}"
        assert tool.annotations.readOnlyHint is _TOOL_POLICIES[tool.name].read_only

    db_writes: list[str] = []
    s3_writes: list[str] = []
    monkeypatch.setattr(
        library_service,
        "create_document",
        lambda *_a, **_k: db_writes.append("create_document") or (_ for _ in ()).throw(AssertionError("write called")),
    )
    monkeypatch.setattr(
        library_service,
        "_put_s3_bytes",
        lambda *_a, **_k: s3_writes.append("put_s3_bytes") or ("k", "sha", 0),
    )
    monkeypatch.setattr(
        strategy_service,
        "with_app_runtime",
        lambda *_a, **_k: db_writes.append("backtest_trigger") or 1,
    )

    sample_args: dict[str, dict[str, Any]] = {
        "panel_universes": {},
        "panel_coverage": {},
        "panel_macro": {},
        "strategy_rankings": {"request": {}},
        "strategy_backtests": {"request": {}},
        "strategy_backtest_detail": {"request": {"run_id": "run:1"}},
        "strategy_backtest_trigger": {"request": {}},
        "entities_holdings": {"request": {}},
        "entities_themes": {"request": {"theme_id": "ai"}},
        "entities_trace": {"request": {"issuer_id": "issuer:1"}},
        "entities_supply_chain": {"request": {"issuer_id": "issuer:1"}},
        "entities_analyst_ratings": {"request": {"issuer_id": "issuer:1"}},
        "entities_detail": {"request": {"issuer_id": "issuer:1"}},
        "library_report": {
            "request": {
                "report_kind": "theme_ranking",
                "target_entity_ids": ["theme:large_model_value"],
                "cutoff_at": datetime(2026, 6, 30, tzinfo=UTC).isoformat(),
            }
        },
        "library_card_export": {
            "request": {
                "report_kind": "theme_ranking",
                "target_entity_ids": ["theme:large_model_value"],
                "cutoff_at": datetime(2026, 6, 30, tzinfo=UTC).isoformat(),
                "card_kind": "ranking",
                "format": "html",
                "persist": True,
            }
        },
        "library_documents_list": {},
        "library_document_create": {"request": {"source_artifact_id": "note:1", "content": "hello"}},
        "library_document_detail": {"request": {"document_id": "doc:1"}},
        "admin_ops_snapshot": {},
        "admin_datahub_facts": {},
    }

    # Tier 0: Unbound principal fails closed on EVERY registered MCP tool.
    for name in sorted(registered):
        with bind_mcp_principal_kind(None):
            with pytest.raises(ToolError, match="authentication required"):
                await server.call_tool(name, sample_args[name])

    # Tier 1: MEMBER (MCP_READONLY_TOKEN) is denied admin & mutating tools with zero DB/S3 writes.
    readonly_denied = {
        "admin_ops_snapshot": "administrator principal required",
        "admin_datahub_facts": "administrator principal required",
        "strategy_backtest_trigger": "administrator principal required",
        "library_document_create": "read-only MCP token cannot invoke mutating tool",
        "library_card_export": "read-only MCP token cannot persist card exports",
    }
    for name, expected_msg in readonly_denied.items():
        with bind_mcp_principal_kind(PrincipalKind.MEMBER):
            with pytest.raises(ToolError, match=expected_msg):
                await server.call_tool(name, sample_args[name])

    assert db_writes == []
    assert s3_writes == []
