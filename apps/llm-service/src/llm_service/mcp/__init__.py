"""Domain-modular FastMCP composition root."""

from __future__ import annotations

import logging

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from truealpha_runtime.issuer_modules_mart import IssuerModuleReader
from truealpha_runtime.research_report import ResearchReadPort
from truealpha_runtime.research_report_mart import PostgresMetricNodeValueRepository

from llm_service.config import settings
from llm_service.mcp._policy import _TOOL_POLICIES, MART_READ_FAILED_MESSAGE, AuditedFastMCP, _ToolPolicy
from llm_service.mcp.admin import register_admin_tools
from llm_service.mcp.entities import register_entities_tools
from llm_service.mcp.library import register_library_tools
from llm_service.mcp.panel import register_panel_tools
from llm_service.mcp.strategy import register_strategy_tools


def build_mcp_server(
    *,
    metric_node_repository: PostgresMetricNodeValueRepository | None = None,
    research_repository: ResearchReadPort | None = None,
    issuer_module_reader: IssuerModuleReader | None = None,
) -> FastMCP:
    root_logger = logging.getLogger()
    had_handlers = bool(root_logger.handlers)
    server = AuditedFastMCP(
        "truealpha-mcp",
        streamable_http_path="/",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=settings.mcp_dns_rebinding_protection,
            allowed_hosts=settings.mcp_allowed_hosts,
            allowed_origins=settings.mcp_allowed_origins,
        ),
    )
    if not had_handlers:
        for handler in list(root_logger.handlers):
            if type(handler).__name__ == "RichHandler":
                root_logger.removeHandler(handler)
    url = settings.database_url
    register_panel_tools(server, metric_node_repository=metric_node_repository)
    register_strategy_tools(server)
    register_entities_tools(server, issuer_module_reader=issuer_module_reader)
    register_library_tools(server, research_repository=research_repository, database_url=url)
    register_admin_tools(server)
    return server


__all__ = [
    "AuditedFastMCP",
    "MART_READ_FAILED_MESSAGE",
    "_TOOL_POLICIES",
    "_ToolPolicy",
    "build_mcp_server",
]
