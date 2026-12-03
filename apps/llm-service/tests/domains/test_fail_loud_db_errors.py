"""Counterfactual DB fault-injection tests proving fail-loud HTTP 503 / MCP ToolError (CF-8)."""

from __future__ import annotations

import psycopg
import pytest
from fastapi.testclient import TestClient
from llm_service.main import app
from llm_service.mcp_auth import bind_mcp_principal_kind
from llm_service.mcp_server import MART_READ_FAILED_MESSAGE, build_mcp_server
from llm_service.services import auth_service, entities_service, panel_service, strategy_service
from mcp.server.fastmcp.exceptions import ToolError
from truealpha_runtime.access import PrincipalKind

pytestmark = pytest.mark.gate


def _raise_db_error(*_args: object, **_kwargs: object) -> object:
    raise psycopg.OperationalError("simulated database outage")


def test_cf8_http_domains_fail_loud_with_503_on_database_error(monkeypatch: pytest.MonkeyPatch) -> None:
    member = auth_service.PrincipalRecord(principal_id="p:1", tenant_id="t:1", principal_kind=PrincipalKind.MEMBER)
    monkeypatch.setattr(auth_service, "resolve_principal_from_token", lambda *_a, **_k: member)
    monkeypatch.setattr(panel_service, "with_mart_readonly", _raise_db_error)
    monkeypatch.setattr(strategy_service, "with_mart_readonly", _raise_db_error)
    monkeypatch.setattr(entities_service, "with_mart_readonly", _raise_db_error)

    client = TestClient(app, raise_server_exceptions=False)
    headers = {"Authorization": "Bearer any-token"}

    for route in ("/api/v1/panel/coverage", "/api/v1/strategy/rankings", "/api/v1/entities/issuer:test"):
        resp = client.get(route, headers=headers)
        assert resp.status_code == 503, f"{route} returned {resp.status_code} ({resp.text}), expected 503"
        assert resp.json() == {"detail": "database_unavailable"}


@pytest.mark.anyio
async def test_cf8_mcp_tools_fail_loud_with_tool_error_on_database_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(panel_service, "with_mart_readonly", _raise_db_error)
    monkeypatch.setattr(entities_service, "with_mart_readonly", _raise_db_error)

    server = build_mcp_server()
    with bind_mcp_principal_kind(PrincipalKind.ADMINISTRATOR):
        with pytest.raises(ToolError, match=MART_READ_FAILED_MESSAGE):
            await server.call_tool("panel_coverage", {})
        with pytest.raises(ToolError, match=MART_READ_FAILED_MESSAGE):
            await server.call_tool("entities_detail", {"request": {"issuer_id": "issuer:test"}})
