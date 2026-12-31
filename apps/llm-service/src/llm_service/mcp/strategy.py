"""Strategy MCP tools (`strategy_rankings`, `strategy_backtests`, `strategy_backtest_detail`, `strategy_backtest_trigger`)."""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import Field

from llm_service.mcp._policy import _TOOL_POLICIES, _ToolModel
from llm_service.services.auth_service import MCP_OWNER_PRINCIPAL_ID, resolve_mcp_access_context
from llm_service.services.strategy_service import (
    DASHBOARD_STRATEGY_ID,
    BacktestDetailResponse,
    BacktestRunsResponse,
    RankingsResponse,
    TriggerBacktestRequest,
    TriggerBacktestResponse,
    get_backtest_detail,
    get_rankings,
    list_backtest_runs,
    trigger_backtest_run,
)


class StrategyRankingsToolRequest(_ToolModel):
    strategy_id: str = DASHBOARD_STRATEGY_ID
    universe: str | None = "all"
    cutoff: str | None = None
    convention: str | None = None
    factor_key: str | None = None
    sort_dir: str | None = None
    q: str | None = None
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=1000, ge=1, le=1000)


class StrategyBacktestsToolRequest(_ToolModel):
    limit: int = Field(default=20, ge=1, le=100)
    strategy_key: str | None = None


class StrategyBacktestDetailToolRequest(_ToolModel):
    run_id: str


class StrategyBacktestTriggerToolRequest(_ToolModel):
    definition_resource: str | None = None
    custom_definition: dict[str, Any] | None = None
    release_manifest_id: str | None = Field(default=None, max_length=128)
    start_cutoff: str | None = None
    end_cutoff: str | None = None
    executed_at: str | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)


def register_strategy_tools(server: FastMCP) -> None:
    @server.tool(
        name="strategy_rankings",
        description="Read the latest governed strategy rankings and definition review_state from mart.",
        annotations=_TOOL_POLICIES["strategy_rankings"].annotations(),
    )
    def strategy_rankings(request: StrategyRankingsToolRequest | None = None) -> RankingsResponse:
        req = request or StrategyRankingsToolRequest()
        return get_rankings(
            resolve_mcp_access_context(),
            strategy_id=req.strategy_id,
            universe=req.universe,
            cutoff=req.cutoff,
            convention=req.convention,
            factor_key=req.factor_key,
            sort_dir=req.sort_dir,
            q=req.q,
            offset=req.offset,
            limit=req.limit,
        )

    @server.tool(
        name="strategy_backtests",
        description="List governed backtest execution runs and performance summaries from mart.",
        annotations=_TOOL_POLICIES["strategy_backtests"].annotations(),
    )
    def strategy_backtests(request: StrategyBacktestsToolRequest | None = None) -> BacktestRunsResponse:
        req = request or StrategyBacktestsToolRequest()
        return list_backtest_runs(strategy_key=req.strategy_key, limit=req.limit)

    @server.tool(
        name="strategy_backtest_detail",
        description="Read a governed backtest run's valuations, trades, and stored limitations from mart.",
        annotations=_TOOL_POLICIES["strategy_backtest_detail"].annotations(),
    )
    def strategy_backtest_detail(
        request: StrategyBacktestDetailToolRequest,
    ) -> BacktestDetailResponse:
        detail = get_backtest_detail(request.run_id)
        if detail is None:
            raise ToolError("backtest_not_found")
        return detail

    @server.tool(
        name="strategy_backtest_trigger",
        description="Queue a governed nightly backtest pipeline execution via ops.pipeline_trigger_requests.",
        annotations=_TOOL_POLICIES["strategy_backtest_trigger"].annotations(),
    )
    def strategy_backtest_trigger(request: StrategyBacktestTriggerToolRequest | None = None) -> TriggerBacktestResponse:
        req = request or StrategyBacktestTriggerToolRequest()
        return trigger_backtest_run(
            MCP_OWNER_PRINCIPAL_ID,
            TriggerBacktestRequest(
                definition_resource=req.definition_resource,
                custom_definition=req.custom_definition,
                release_manifest_id=req.release_manifest_id,
                start_cutoff=req.start_cutoff,
                end_cutoff=req.end_cutoff,
                executed_at=req.executed_at,
                idempotency_key=req.idempotency_key,
            ),
        )
