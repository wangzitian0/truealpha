"""Panel MCP tools (`panel_universes`, `panel_coverage`, `panel_macro`)."""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP
from pydantic import Field
from truealpha_runtime.research_report_mart import PostgresMetricNodeValueRepository

from llm_service.mcp._policy import _TOOL_POLICIES, _ToolModel
from llm_service.services.auth_service import resolve_mcp_access_context
from llm_service.services.panel_service import (
    DASHBOARD_STRATEGY_ID,
    MacroPanelResponse,
    PanelCoverageResponse,
    UniverseOverviewResponse,
    load_macro_curve,
    load_universes_panel,
    load_wide_panel_coverage,
)


class PanelCoverageToolRequest(_ToolModel):
    strategy_id: str = DASHBOARD_STRATEGY_ID
    universe: str | None = None
    cutoff: str | None = None
    node_key: str | None = None
    issuer_id: str | None = None
    limit: int = Field(default=100, ge=1, le=500)


def register_panel_tools(
    server: FastMCP,
    *,
    metric_node_repository: PostgresMetricNodeValueRepository | None = None,
) -> None:
    @server.tool(
        name="panel_universes",
        description="Read governed universe ruleset heads, history, and constituent members.",
        annotations=_TOOL_POLICIES["panel_universes"].annotations(),
    )
    def panel_universes() -> UniverseOverviewResponse:
        return load_universes_panel()

    @server.tool(
        name="panel_coverage",
        description="Read wide-panel input coverage, exclusions, and metric-forest node values at the governed head.",
        annotations=_TOOL_POLICIES["panel_coverage"].annotations(),
    )
    def panel_coverage(
        request: PanelCoverageToolRequest | None = None,
    ) -> PanelCoverageResponse:
        req = request or PanelCoverageToolRequest()
        return load_wide_panel_coverage(
            resolve_mcp_access_context(),
            strategy_id=req.strategy_id,
            universe=req.universe,
            cutoff=req.cutoff,
            node_key=req.node_key,
            issuer_id=req.issuer_id,
            limit=req.limit,
            metric_node_repository=metric_node_repository,
        )

    @server.tool(
        name="panel_macro",
        description="Read U.S. Treasury par yield curve freshness and 12-month macro series history.",
        annotations=_TOOL_POLICIES["panel_macro"].annotations(),
    )
    def panel_macro() -> MacroPanelResponse:
        return load_macro_curve()
