"""Backward-compatible MCP composition façade delegating to domain modules under `llm_service.mcp`."""

from __future__ import annotations

from llm_service.mcp import (
    _TOOL_POLICIES,
    MART_READ_FAILED_MESSAGE,
    AdminDatahubFactsResponse,
    AuditedFastMCP,
    BacktestReader,
    CompanyProfileReader,
    EtfProfileReader,
    ThemePurityLeaderboardReader,
    _ToolPolicy,
    build_mcp_server,
)

__all__ = [
    "AdminDatahubFactsResponse",
    "AuditedFastMCP",
    "BacktestReader",
    "CompanyProfileReader",
    "EtfProfileReader",
    "MART_READ_FAILED_MESSAGE",
    "ThemePurityLeaderboardReader",
    "_TOOL_POLICIES",
    "_ToolPolicy",
    "build_mcp_server",
]
