"""Shared MCP authorization policy, tool annotations, and audited FastMCP wrapper."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg
from infra2_sdk.telemetry import bind_log_context
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict
from truealpha_runtime.access import PrincipalKind
from truealpha_runtime.checks import redact_postgres_exception

from llm_service.config import settings
from llm_service.mcp_auth import (
    MCP_PRINCIPAL_SCOPE_KEY,
    bind_mcp_principal_kind,
    current_mcp_principal_kind,
)
from llm_service.services.auth_service import resolve_mcp_access_context

logger = logging.getLogger("llm_service.mcp_server")
MART_READ_FAILED_MESSAGE = "the mart read failed; the detail is in the service log"


class _ToolModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


@dataclass(frozen=True)
class _ToolPolicy:
    read_only: bool
    requires_admin: bool
    destructive: bool = False

    def annotations(self) -> ToolAnnotations:
        return ToolAnnotations(readOnlyHint=self.read_only, destructiveHint=self.destructive)


_TOOL_POLICIES: dict[str, _ToolPolicy] = {
    "panel_universes": _ToolPolicy(read_only=True, requires_admin=False),
    "panel_coverage": _ToolPolicy(read_only=True, requires_admin=False),
    "panel_macro": _ToolPolicy(read_only=True, requires_admin=False),
    "strategy_rankings": _ToolPolicy(read_only=True, requires_admin=False),
    "strategy_backtests": _ToolPolicy(read_only=True, requires_admin=False),
    "strategy_backtest_detail": _ToolPolicy(read_only=True, requires_admin=False),
    "strategy_backtest_trigger": _ToolPolicy(read_only=False, requires_admin=True),
    "entities_holdings": _ToolPolicy(read_only=True, requires_admin=False),
    "entities_themes": _ToolPolicy(read_only=True, requires_admin=False),
    "entities_trace": _ToolPolicy(read_only=True, requires_admin=False),
    "entities_supply_chain": _ToolPolicy(read_only=True, requires_admin=False),
    "entities_analyst_ratings": _ToolPolicy(read_only=True, requires_admin=False),
    "entities_detail": _ToolPolicy(read_only=True, requires_admin=False),
    "library_report": _ToolPolicy(read_only=True, requires_admin=False),
    "library_cards_list": _ToolPolicy(read_only=True, requires_admin=False),
    "library_card_export": _ToolPolicy(read_only=True, requires_admin=False),
    "library_documents_list": _ToolPolicy(read_only=True, requires_admin=False),
    "library_document_create": _ToolPolicy(read_only=False, requires_admin=False),
    "library_document_detail": _ToolPolicy(read_only=True, requires_admin=False),
    "admin_ops_snapshot": _ToolPolicy(read_only=True, requires_admin=True),
    "admin_datahub_facts": _ToolPolicy(read_only=True, requires_admin=True),
}


def authorize_mcp_tool(name: str, arguments: dict[str, Any] | None, principal_kind: PrincipalKind | None) -> None:
    if principal_kind is None:
        raise ToolError("authentication required")
    policy = _TOOL_POLICIES.get(name)
    if policy is None:
        raise ToolError(f"tool {name!r} has no declared access policy")
    if policy.requires_admin and principal_kind is not PrincipalKind.ADMINISTRATOR:
        raise ToolError("administrator principal required")
    if not policy.read_only and principal_kind is not PrincipalKind.ADMINISTRATOR:
        raise ToolError("read-only MCP token cannot invoke mutating tool")
    if name == "library_card_export" and isinstance(arguments, dict):
        nested = arguments.get("request")
        req_payload = nested if isinstance(nested, dict) else arguments
        if bool(req_payload.get("persist")) and principal_kind is not PrincipalKind.ADMINISTRATOR:
            raise ToolError("read-only MCP token cannot persist card exports")


class AuditedFastMCP(FastMCP):
    def _request_principal_kind(self) -> PrincipalKind | None:
        try:
            request = self._mcp_server.request_context.request
        except LookupError:
            return current_mcp_principal_kind()
        scope = getattr(request, "scope", None)
        if isinstance(scope, dict) and isinstance(scope.get(MCP_PRINCIPAL_SCOPE_KEY), PrincipalKind):
            return scope[MCP_PRINCIPAL_SCOPE_KEY]
        return current_mcp_principal_kind()

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        started = datetime.now(UTC)
        outcome = "error"
        principal_kind = self._request_principal_kind()
        with bind_mcp_principal_kind(principal_kind):
            principal_id = "unauthenticated"
            ctx_fields = {"mcp_tool": name}
            if principal_kind is not None:
                ctx_fields["principal_kind"] = principal_kind.value
            try:
                authorize_mcp_tool(name, arguments, principal_kind)
                principal_id = resolve_mcp_access_context().principal_id
                with bind_log_context(**ctx_fields, principal_id=principal_id):
                    result = await super().call_tool(name, arguments)
                outcome = "ok"
                return result
            except (ToolError, psycopg.Error) as exc:
                db_err = exc.__cause__ if isinstance(exc, ToolError) else exc
                if isinstance(db_err, psycopg.Error):
                    with bind_log_context(**ctx_fields, principal_id=principal_id):
                        logger.warning(
                            "mcp tool database error: tool=%s error=%s",
                            name,
                            redact_postgres_exception(
                                db_err,
                                database_url=settings.database_url,
                                connect_timeout_seconds=settings.database_connect_timeout_seconds,
                            ),
                        )
                    raise ToolError(MART_READ_FAILED_MESSAGE) from None
                raise
            finally:
                elapsed_ms = round((datetime.now(UTC) - started).total_seconds() * 1000)
                with bind_log_context(**ctx_fields, principal_id=principal_id):
                    logger.info(
                        "mcp tool call: tool=%s principal=%s outcome=%s duration_ms=%d",
                        name,
                        principal_id,
                        outcome,
                        elapsed_ms,
                    )
