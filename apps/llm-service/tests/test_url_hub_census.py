"""Counterfactual URL-as-Hub census and dead-endpoint ratchet (CF-9)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from llm_service.main import app
from llm_service.mcp_server import build_mcp_server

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
_SYSTEM_PATHS = frozenset({"/livez", "/readyz", "/health"})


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


def test_cf9_zero_cards_materialize_residue_across_app_and_common() -> None:
    """Retired /cards/materialize path must not linger in runtime source across apps/ or common/."""
    pattern = re.compile(r"/cards/materialize")
    hits: list[str] = []
    for rel_dir in ("apps/llm-service/src", "apps/app-web/src", "common"):
        root = REPO_ROOT / rel_dir
        for file_path in root.rglob("*"):
            if file_path.is_file() and file_path.suffix in {".py", ".ts", ".tsx", ".json", ".md"}:
                if pattern.search(file_path.read_text(encoding="utf-8")):
                    hits.append(str(file_path.relative_to(REPO_ROOT)))
    assert not hits, f"Found retired /cards/materialize reference(s): {hits}"
