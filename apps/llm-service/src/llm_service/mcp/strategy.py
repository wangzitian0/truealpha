"""Strategy MCP tools (`strategy_rankings`, `strategy_backtests`, `strategy_backtest_detail`, `strategy_backtest_trigger`)."""

from __future__ import annotations

from typing import Any, Protocol

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict
from truealpha_runtime.strategy_run import StrategyRunReadRepository, StrategyRunReport, StrategyRunUnavailable
from truealpha_runtime.strategy_run_postgres import PostgresStrategyRunRepository

from llm_service.mcp._policy import _TOOL_POLICIES, _ToolModel
from llm_service.services.auth_service import MCP_OWNER_PRINCIPAL_ID, resolve_mcp_access_context
from llm_service.services.strategy_service import (
    DASHBOARD_STRATEGY_ID,
    BacktestDetailResponse,
    BacktestRunsResponse,
    TriggerBacktestRequest,
    TriggerBacktestResponse,
    call_strategy_repository,
    get_backtest_detail,
    list_backtest_runs,
    trigger_backtest_run,
)


class BacktestReader(Protocol):
    def get_backtest_report(
        self, *, run_id: str | None = None, strategy_key: str | None = None, limit: int = 10
    ) -> dict[str, Any]: ...


class StrategyRankingsToolRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    strategy_id: str = DASHBOARD_STRATEGY_ID
    universe: str | None = None
    convention: str = "historical_cagr"


class StrategyBacktestsToolRequest(_ToolModel):
    strategy_key: str | None = None
    limit: int = 20


class StrategyBacktestDetailToolRequest(_ToolModel):
    run_id: str


class StrategyBacktestTriggerToolRequest(_ToolModel):
    definition_resource: str | None = None
    custom_definition: dict[str, Any] | None = None
    release_manifest_id: str | None = None
    start_cutoff: str | None = None
    end_cutoff: str | None = None
    executed_at: str | None = None
    idempotency_key: str | None = None


def register_strategy_tools(
    server: FastMCP,
    *,
    repository: StrategyRunReadRepository | None = None,
    backtest_reader: BacktestReader | None = None,
    database_url: str,
) -> None:
    active_repository = repository or PostgresStrategyRunRepository(database_url=database_url)

    @server.tool(
        name="strategy_rankings",
        description="Read the latest governed strategy rankings and definition review_state from mart.",
        annotations=_TOOL_POLICIES["strategy_rankings"].annotations(),
    )
    def strategy_rankings(request: StrategyRankingsToolRequest) -> StrategyRunReport | StrategyRunUnavailable:
        return call_strategy_repository(
            active_repository,
            strategy_id=request.strategy_id,
            context=resolve_mcp_access_context(),
            universe=request.universe,
            convention=request.convention,
        )

    @server.tool(
        name="strategy_backtests",
        description="List governed backtest execution runs and performance summaries from mart.",
        annotations=_TOOL_POLICIES["strategy_backtests"].annotations(),
    )
    def strategy_backtests(request: StrategyBacktestsToolRequest) -> BacktestRunsResponse | dict[str, Any]:
        if backtest_reader is not None:
            return backtest_reader.get_backtest_report(strategy_key=request.strategy_key, limit=request.limit)
        return list_backtest_runs(strategy_key=request.strategy_key, limit=request.limit)

    @server.tool(
        name="strategy_backtest_detail",
        description="Read a governed backtest run's valuations, trades, and stored limitations from mart.",
        annotations=_TOOL_POLICIES["strategy_backtest_detail"].annotations(),
    )
    def strategy_backtest_detail(
        request: StrategyBacktestDetailToolRequest,
    ) -> BacktestDetailResponse | dict[str, Any]:
        if backtest_reader is not None:
            return backtest_reader.get_backtest_report(run_id=request.run_id)
        detail = get_backtest_detail(request.run_id)
        if detail is None:
            return {"run_id": request.run_id, "available": False, "reason": "backtest_not_found"}
        return detail

    @server.tool(
        name="strategy_backtest_trigger",
        description="Queue a governed nightly backtest pipeline execution via ops.pipeline_trigger_requests.",
        annotations=_TOOL_POLICIES["strategy_backtest_trigger"].annotations(),
    )
    def strategy_backtest_trigger(request: StrategyBacktestTriggerToolRequest) -> TriggerBacktestResponse:
        return trigger_backtest_run(
            MCP_OWNER_PRINCIPAL_ID,
            TriggerBacktestRequest(
                definition_resource=request.definition_resource,
                custom_definition=request.custom_definition,
                release_manifest_id=request.release_manifest_id,
                start_cutoff=request.start_cutoff,
                end_cutoff=request.end_cutoff,
                executed_at=request.executed_at,
                idempotency_key=request.idempotency_key,
            ),
        )
