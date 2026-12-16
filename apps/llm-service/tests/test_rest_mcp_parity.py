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
    CardExportResponse,
    CreateDocumentResponse,
    DocumentDetailResponse,
    DocumentListResponse,
    LibraryReportResponse,
    ResearchCardListResponse,
)
from llm_service.services.panel_service import MacroPanelResponse, PanelCoverageResponse, UniverseOverviewResponse
from llm_service.services.strategy_service import (
    BacktestDetailResponse,
    BacktestRunsResponse,
    RankingsResponse,
    TriggerBacktestResponse,
)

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


_UNSET = object()


def _deref(schema: dict[str, Any], defs: dict[str, Any]) -> dict[str, Any]:
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        return _deref(defs.get(name, {}), defs)
    for key in ("anyOf", "oneOf"):
        if key in schema:
            non_null = [opt for opt in schema[key] if opt.get("type") != "null"]
            if len(non_null) == 1:
                return _deref(non_null[0], defs)
    return schema


def _prop_default(prop_schema: dict[str, Any], defs: dict[str, Any], *, is_required: bool) -> Any:
    if "default" in prop_schema:
        return prop_schema["default"]
    resolved = _deref(prop_schema, defs)
    if "default" in resolved:
        return resolved["default"]
    return _UNSET if is_required else None


def _output_signatures(schema: dict[str, Any], defs: dict[str, Any]) -> list[frozenset[str]]:
    resolved = _deref(schema, defs)
    if "properties" in resolved and set(resolved["properties"]) == {"result"}:
        resolved = _deref(resolved["properties"]["result"], defs)
    for key in ("anyOf", "oneOf"):
        if key in resolved:
            sigs: list[frozenset[str]] = []
            for branch in resolved[key]:
                b_res = _deref(branch, defs)
                assert b_res.get("type") == "object" and "properties" in b_res, (
                    f"untyped object branch in schema: {branch!r}"
                )
                sigs.append(frozenset(b_res["properties"]))
            return sigs
    assert resolved.get("type") == "object" and "properties" in resolved, (
        f"untyped schema (missing explicit properties): {schema!r}"
    )
    return [frozenset(resolved["properties"])]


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


@pytest.mark.anyio
async def test_cf3_all_21_mcp_tools_match_openapi_input_and_output_schemas() -> None:
    """Every registered MCP tool's live list_tools() inputSchema and outputSchema must match OpenAPI 1:1."""
    server = build_mcp_server()
    tools = await server.list_tools()
    openapi_ops = _openapi_operations()
    openapi_schemas = app.openapi()["components"]["schemas"]

    assert len(tools) == 21
    for tool in sorted(tools, key=lambda t: t.name):
        meta = openapi_ops[tool.name]["meta"]

        # 1. Input schema & default-value parity (REST parameters or requestBody vs MCP inputSchema)
        rest_props: set[str] = set()
        rest_required: set[str] = set()
        rest_defaults: dict[str, Any] = {}
        for param in meta.get("parameters", []):
            name = param["name"]
            is_req = bool(param.get("required"))
            rest_props.add(name)
            if is_req:
                rest_required.add(name)
            rest_defaults[name] = _prop_default(param.get("schema", {}), openapi_schemas, is_required=is_req)
        rb = meta.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
        if rb:
            body_obj = _deref(rb, openapi_schemas)
            body_props = body_obj.get("properties", {})
            body_req = set(body_obj.get("required", []))
            rest_props.update(body_props)
            rest_required.update(body_req)
            for name, prop_schema in body_props.items():
                rest_defaults[name] = _prop_default(prop_schema, openapi_schemas, is_required=name in body_req)

        in_schema = tool.inputSchema
        in_defs = in_schema.get("$defs", {})
        if "request" in in_schema.get("properties", {}):
            req_obj = _deref(in_schema["properties"]["request"], in_defs)
            mcp_prop_map = req_obj.get("properties", {})
            mcp_props = set(mcp_prop_map)
            mcp_required = set(req_obj.get("required", []))
        else:
            mcp_prop_map = in_schema.get("properties", {})
            mcp_props = set(mcp_prop_map)
            mcp_required = set(in_schema.get("required", []))
        mcp_defaults = {
            name: _prop_default(prop_schema, in_defs, is_required=name in mcp_required)
            for name, prop_schema in mcp_prop_map.items()
        }

        assert mcp_props == rest_props, f"{tool.name} input fields drifted: mcp={mcp_props} rest={rest_props}"
        assert mcp_required == rest_required, (
            f"{tool.name} required inputs drifted: mcp={mcp_required} rest={rest_required}"
        )
        assert mcp_defaults == rest_defaults, (
            f"{tool.name} input defaults drifted: mcp={mcp_defaults} rest={rest_defaults}"
        )

        # 2. Output schema parity (strict typed object(s), identical property sets, zero raw dict fallback)
        assert tool.outputSchema is not None, f"{tool.name} missing MCP outputSchema"
        mcp_sigs = set(_output_signatures(tool.outputSchema, tool.outputSchema.get("$defs", {})))
        resp_schema = next(
            resp["content"]["application/json"]["schema"]
            for code, resp in meta.get("responses", {}).items()
            if code in {"200", "201", "202"}
        )
        rest_sigs = set(_output_signatures(resp_schema, openapi_schemas))
        assert mcp_sigs == rest_sigs, f"{tool.name} outputSchema diverged from OpenAPI: mcp={mcp_sigs} rest={rest_sigs}"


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
        "strategy_backtest_trigger": TriggerBacktestResponse,
        "entities_holdings": FundValuationsResponse,
        "entities_themes": ThemesResponse,
        "entities_trace": TraceResponse,
        "entities_detail": EntityDetailResponse,
        "library_report": LibraryReportResponse,
        "library_cards_list": ResearchCardListResponse,
        "library_card_export": CardExportResponse,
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


def test_cf3_entity_route_is_single_segment() -> None:
    """Multi-segment entity paths must return 404."""
    admin = PrincipalRecord(principal_id="p:adm", tenant_id="t:1", principal_kind="administrator")
    app.dependency_overrides[_deps.require_principal] = lambda: admin
    app.dependency_overrides[_deps.require_admin] = lambda: admin
    try:
        client = TestClient(app)
        nested = client.get("/api/v1/entities/foo/bar/baz")
    finally:
        app.dependency_overrides.clear()

    assert nested.status_code == 404, f"Greedy :path route caught multi-segment path: {nested.status_code}"
