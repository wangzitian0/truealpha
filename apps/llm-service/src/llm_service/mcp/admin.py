"""Admin MCP tools (`admin_ops_snapshot`, `admin_datahub_facts`)."""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel

from llm_service.mcp._policy import _TOOL_POLICIES
from llm_service.services.admin_service import (
    DatahubStatsResponse,
    OpsOverviewResponse,
    build_datahub_fact_diff,
    get_datahub_stats,
    get_ops_overview,
)


class AdminDatahubFactsResponse(BaseModel):
    facts: DatahubStatsResponse
    diff: dict[str, Any]


def register_admin_tools(server: FastMCP) -> None:
    @server.tool(
        name="admin_ops_snapshot",
        description="Read operational Dagster run status, dependency health, served heads, and nightly verdicts.",
        annotations=_TOOL_POLICIES["admin_ops_snapshot"].annotations(),
    )
    def admin_ops_snapshot() -> OpsOverviewResponse:
        return get_ops_overview()

    @server.tool(
        name="admin_datahub_facts",
        description="Read full DataHub telemetry, oracle outcomes, quotas, invariants, and per-run deltas.",
        annotations=_TOOL_POLICIES["admin_datahub_facts"].annotations(),
    )
    def admin_datahub_facts() -> AdminDatahubFactsResponse:
        stats = get_datahub_stats()
        return AdminDatahubFactsResponse(facts=stats, diff=build_datahub_fact_diff(stats))
