"""Counterfactual URL-as-Hub census and dead-endpoint ratchet (CF-9)."""

from __future__ import annotations

from pathlib import Path

import pytest
from llm_service.main import app
from llm_service.mcp import build_mcp_server

pytestmark = pytest.mark.contract

REPO_ROOT = Path(__file__).resolve().parents[3]
_DOMAIN_PREFIXES = (
    "/api/v1/panel",
    "/api/v1/strategy",
    "/api/v1/entities",
    "/api/v1/library",
    "/api/v1/auth",
    "/api/v1/admin",
)
_SYSTEM_PATHS = frozenset({"/health"})


@pytest.mark.anyio
async def test_cf9_every_openapi_path_belongs_to_one_domain_and_has_live_consumer() -> None:
    """Every OpenAPI path must belong to 1 of the 7 MECE domains or system probes and have a web or MCP consumer."""
    app.openapi_schema = None
    spec = app.openapi()
    web_api_ts = (REPO_ROOT / "apps/app-web/src/client/api.ts").read_text(encoding="utf-8")
    web_session_ts = (REPO_ROOT / "apps/app-web/src/server/auth/session.ts").read_text(encoding="utf-8")
    mcp_tool_names = {t.name for t in await build_mcp_server().list_tools()}

    unowned: list[str] = []
    orphan_routes: list[str] = []
    for route_path, methods in sorted(spec["paths"].items()):
        if route_path in _SYSTEM_PATHS:
            continue
        matched = [p for p in _DOMAIN_PREFIXES if route_path == p or route_path.startswith(f"{p}/")]
        if len(matched) != 1:
            unowned.append(route_path)
            continue
        has_web_consumer = f'"{route_path}"' in web_api_ts or f'"{route_path}"' in web_session_ts
        has_mcp_consumer = any(meta.get("operationId") in mcp_tool_names for meta in methods.values())
        if not (has_web_consumer or has_mcp_consumer):
            orphan_routes.append(route_path)

    assert not unowned, f"OpenAPI paths outside the 7 MECE domains: {unowned}"
    assert not orphan_routes, f"OpenAPI /api/v1 paths with zero app-web or MCP consumer: {orphan_routes}"
