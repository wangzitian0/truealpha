"""Entities MCP tools (`entities_holdings`, `entities_themes`, `entities_trace`, `entities_supply_chain`, `entities_analyst_ratings`, `entities_detail`)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

import psycopg
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field
from truealpha_runtime.checks import redact_postgres_exception
from truealpha_runtime.issuer_modules_mart import (
    AnalystRatings,
    IssuerModuleReader,
    IssuerModuleUnavailable,
    SupplyChainExposure,
)

from llm_service.config import settings
from llm_service.mcp._policy import _TOOL_POLICIES, MART_READ_FAILED_MESSAGE, _ToolModel, logger
from llm_service.services.auth_service import resolve_mcp_access_context
from llm_service.services.entities_service import (
    EntityDetailResponse,
    FundValuationsResponse,
    ThemesResponse,
    TraceResponse,
    get_entity_detail,
    get_fund_valuations,
    get_themes_overview,
    get_trace,
    load_analyst_ratings,
    load_supply_chain_exposure,
)


class EntitiesHoldingsToolRequest(_ToolModel):
    fund_id: str | None = None


class EntitiesThemesToolRequest(_ToolModel):
    theme_id: str | None = None
    limit: int | None = Field(default=None, ge=1, le=500)


class EntitiesTraceToolRequest(_ToolModel):
    issuer_id: str
    cutoff: str | None = None
    node_key: str | None = None


class EntitiesIssuerModuleToolRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    issuer_id: str


class EntitiesDetailToolRequest(_ToolModel):
    issuer_id: str
    convention: str | None = None


def _injected_module_row[T: (SupplyChainExposure, AnalystRatings)](
    read: Callable[[str], T | None],
    expected_type: type[T],
    module_name: Literal["supply_chain_exposure", "analyst_ratings"],
    issuer_id: str,
    tool_name: str,
) -> T | IssuerModuleUnavailable:
    try:
        row = read(issuer_id)
    except psycopg.Error as exc:
        logger.error(
            "%s: the mart read failed: %s",
            tool_name,
            redact_postgres_exception(exc, database_url=settings.database_url),
        )
        raise ToolError(MART_READ_FAILED_MESSAGE) from None
    return row if isinstance(row, expected_type) else IssuerModuleUnavailable(issuer_id=issuer_id, module=module_name)


def register_entities_tools(
    server: FastMCP,
    *,
    issuer_module_reader: IssuerModuleReader | None = None,
) -> None:
    @server.tool(
        name="entities_holdings",
        description="Read an ETF virtual-company consolidation profile and holdings valuation from mart.",
        annotations=_TOOL_POLICIES["entities_holdings"].annotations(),
    )
    def entities_holdings(request: EntitiesHoldingsToolRequest | None = None) -> FundValuationsResponse:
        req = request or EntitiesHoldingsToolRequest()
        return get_fund_valuations(fund_id=req.fund_id)

    @server.tool(
        name="entities_themes",
        description="Read the theme purity leaderboard ranking the purest issuers under a thematic definition.",
        annotations=_TOOL_POLICIES["entities_themes"].annotations(),
    )
    def entities_themes(request: EntitiesThemesToolRequest | None = None) -> ThemesResponse:
        req = request or EntitiesThemesToolRequest()
        return get_themes_overview(theme_id=req.theme_id, limit=req.limit)

    @server.tool(
        name="entities_trace",
        description="Resolve a strategy decision output to its mart.metric_node_values and source lineage.",
        annotations=_TOOL_POLICIES["entities_trace"].annotations(),
    )
    def entities_trace(request: EntitiesTraceToolRequest) -> TraceResponse:
        return get_trace(
            resolve_mcp_access_context(),
            issuer_id=request.issuer_id,
            cutoff=request.cutoff,
            node_key=request.node_key,
        )

    @server.tool(
        name="entities_supply_chain",
        description="Read module 3 supply-chain exposure of an issuer from the governed head in mart.served_head.",
        annotations=_TOOL_POLICIES["entities_supply_chain"].annotations(),
    )
    def entities_supply_chain(
        request: EntitiesIssuerModuleToolRequest,
    ) -> SupplyChainExposure | IssuerModuleUnavailable:
        if issuer_module_reader is not None:
            return _injected_module_row(
                issuer_module_reader.supply_chain_exposure,
                SupplyChainExposure,
                "supply_chain_exposure",
                request.issuer_id,
                "entities_supply_chain",
            )
        return load_supply_chain_exposure(issuer_id=request.issuer_id)

    @server.tool(
        name="entities_analyst_ratings",
        description="Read module 4 analyst consensus of an issuer from the governed head in mart.served_head.",
        annotations=_TOOL_POLICIES["entities_analyst_ratings"].annotations(),
    )
    def entities_analyst_ratings(request: EntitiesIssuerModuleToolRequest) -> AnalystRatings | IssuerModuleUnavailable:
        if issuer_module_reader is not None:
            return _injected_module_row(
                issuer_module_reader.analyst_ratings,
                AnalystRatings,
                "analyst_ratings",
                request.issuer_id,
                "entities_analyst_ratings",
            )
        return load_analyst_ratings(issuer_id=request.issuer_id)

    @server.tool(
        name="entities_detail",
        description="Read an issuer's 360 profile across GPPE, valuation tier, valuation gap, PEG, and theme purity.",
        annotations=_TOOL_POLICIES["entities_detail"].annotations(),
    )
    def entities_detail(request: EntitiesDetailToolRequest) -> EntityDetailResponse:
        return get_entity_detail(
            resolve_mcp_access_context(),
            issuer_id=request.issuer_id,
            convention=request.convention,
        )
