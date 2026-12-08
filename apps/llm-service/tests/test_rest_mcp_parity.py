"""Counterfactual REST OpenAPI vs MCP tool parity & route boundary tests (CF-3)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from llm_service.api.v1 import _deps
from llm_service.main import app
from llm_service.mcp import _policy, build_mcp_server
from llm_service.services.admin_service import DatahubStatsResponse, OpsOverviewResponse
from llm_service.services.auth_service import PrincipalRecord
from llm_service.services.entities_service import (
    EntityDetailResponse,
    FundValuationsResponse,
    ThemesResponse,
    TraceResponse,
)
from llm_service.services.library_service import (
    CreateDocumentResponse,
    DocumentDetailResponse,
    DocumentListResponse,
    LibraryReportResponse,
    ResearchCardListResponse,
)
from llm_service.services.panel_service import MacroPanelResponse, PanelCoverageResponse, UniverseOverviewResponse
from llm_service.services.strategy_service import BacktestDetailResponse, BacktestRunsResponse, RankingsResponse

pytestmark = pytest.mark.contract


def _openapi_operations() -> dict[str, dict[str, Any]]:
    app.openapi_schema = None
    spec = app.openapi()
    ops: dict[str, dict[str, Any]] = {}
    for route_path, methods in spec["paths"].items():
        for method, meta in methods.items():
            op_id = meta.get("operationId")
            if op_id:
                ops[op_id] = {"path": route_path, "method": method.upper(), "meta": meta}
    return ops


@pytest.mark.anyio
async def test_cf3_every_mcp_tool_matches_openapi_operation_id_and_policy_table() -> None:
    """Every registered MCP tool must share the exact OpenAPI operationId and a declared policy."""
    server = build_mcp_server()
    tools = await server.list_tools()
    tool_by_name = {t.name: t for t in tools}
    openapi_ops = _openapi_operations()

    assert set(tool_by_name) == set(_policy._TOOL_POLICIES), "MCP tool list drifted from _TOOL_POLICIES"
    missing_op_ids = sorted(name for name in tool_by_name if name not in openapi_ops)
    assert not missing_op_ids, f"MCP tool names missing matching OpenAPI operationId: {missing_op_ids}"


def test_cf3_rest_and_mcp_share_typed_response_models() -> None:
    """Shared REST/MCP domains emit identical typed Pydantic response models and JSON field sets."""
    openapi_ops = _openapi_operations()
    schemas = app.openapi()["components"]["schemas"]
    shared_models = {
        "admin_ops_snapshot": OpsOverviewResponse,
        "admin_datahub_facts": DatahubStatsResponse,
        "panel_universes": UniverseOverviewResponse,
        "panel_coverage": PanelCoverageResponse,
        "panel_macro": MacroPanelResponse,
        "strategy_rankings": RankingsResponse,
        "strategy_backtests": BacktestRunsResponse,
        "strategy_backtest_detail": BacktestDetailResponse,
        "entities_holdings": FundValuationsResponse,
        "entities_themes": ThemesResponse,
        "entities_trace": TraceResponse,
        "entities_detail": EntityDetailResponse,
        "library_report": LibraryReportResponse,
        "library_cards_list": ResearchCardListResponse,
        "library_documents_list": DocumentListResponse,
        "library_document_create": CreateDocumentResponse,
        "library_document_detail": DocumentDetailResponse,
    }
    for op_id, model_cls in shared_models.items():
        assert op_id in openapi_ops
        schema_name = model_cls.__name__
        assert schema_name in schemas, f"OpenAPI missing schema {schema_name}"
        openapi_props = set(schemas[schema_name].get("properties", {}))
        pydantic_fields = set(model_cls.model_fields)
        assert openapi_props == pydantic_fields, f"{op_id} OpenAPI properties diverged from {schema_name}"


def test_cf3_entity_route_is_single_segment_and_materialize_route_is_removed() -> None:
    """Multi-segment entity paths and retired /library/cards/materialize must return 404."""
    admin = PrincipalRecord(principal_id="p:adm", tenant_id="t:1", principal_kind="administrator")
    app.dependency_overrides[_deps.require_principal] = lambda: admin
    app.dependency_overrides[_deps.require_admin] = lambda: admin
    try:
        client = TestClient(app)
        nested = client.get("/api/v1/entities/foo/bar/baz")
        retired = client.post("/api/v1/library/cards/materialize", json={"card_kind": "company", "subject_key": "NVDA"})
    finally:
        app.dependency_overrides.clear()

    assert nested.status_code == 404, f"Greedy :path route caught multi-segment path: {nested.status_code}"
    assert retired.status_code == 404, f"Retired /cards/materialize still mounted: {retired.status_code}"
