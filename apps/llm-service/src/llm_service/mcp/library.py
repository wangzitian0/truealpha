"""Library MCP tools (`library_report`, `library_card_export`, `library_documents_list`, `library_document_create`, `library_document_detail`)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import Field
from truealpha_runtime.research_cards import CardKind
from truealpha_runtime.research_report import (
    ReportSectionKind,
    ResearchReadPort,
    ResearchReportKind,
)
from truealpha_runtime.research_report_mart import MartResearchReadRepository

from llm_service.mcp._policy import _TOOL_POLICIES, _ToolModel
from llm_service.services.auth_service import resolve_mcp_access_context
from llm_service.services.library_service import (
    CardExportRequest,
    CardExportResponse,
    CreateDocumentResponse,
    DocumentDetailResponse,
    DocumentListResponse,
    LibraryReportResponse,
    ResearchCardListResponse,
    build_library_report,
    create_document,
    export_or_render_card,
    get_document_detail,
    list_documents,
    list_research_cards,
)


class LibraryReportToolRequest(_ToolModel):
    report_kind: ResearchReportKind = ResearchReportKind.THEME_RANKING
    target_entity_ids: tuple[str, ...] = ("theme:large_model_value",)
    cutoff_at: datetime | None = None
    section_kinds: tuple[ReportSectionKind, ...] = ()
    strategy_id: str | None = None
    title: str | None = None
    format: Literal["json", "markdown"] = "json"


class LibraryCardsListToolRequest(_ToolModel):
    card_kind: CardKind | None = None
    universe: str | None = None
    limit: int | None = Field(default=None, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class LibraryCardExportToolRequest(_ToolModel):
    card_kind: CardKind = CardKind.RANKING
    universe: str | None = "all"
    issuer_id: str | None = None
    cutoff: str | None = None
    convention: str = "normalized"
    preset: str | None = "study-notes"
    page: int | None = None
    title: str | None = None
    format: Literal["html", "json"] = "html"
    persist: bool = False


class LibraryDocumentsListToolRequest(_ToolModel):
    limit: int | None = Field(default=None, ge=1, le=200)
    before_created_at: str | None = None
    before_document_id: str | None = None


class LibraryDocumentCreateToolRequest(_ToolModel):
    source_artifact_id: str
    content: str
    content_type: str = "text/plain; charset=utf-8"


class LibraryDocumentDetailToolRequest(_ToolModel):
    document_id: str


def register_library_tools(
    server: FastMCP,
    *,
    research_repository: ResearchReadPort | None = None,
    database_url: str,
) -> None:
    active_research = research_repository or MartResearchReadRepository(database_url=database_url)

    @server.tool(
        name="library_report",
        description="Assemble a deterministic research report (JSON or Markdown) over mart outputs.",
        annotations=_TOOL_POLICIES["library_report"].annotations(),
    )
    def library_report(request: LibraryReportToolRequest | None = None) -> LibraryReportResponse:
        req = request or LibraryReportToolRequest()
        try:
            return build_library_report(
                resolve_mcp_access_context(),
                report_kind=req.report_kind,
                target_entity_ids=req.target_entity_ids,
                cutoff_at=req.cutoff_at,
                section_kinds=req.section_kinds,
                strategy_id=req.strategy_id,
                title=req.title,
                output_format=req.format,
                research_repo=active_research,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    @server.tool(
        name="library_cards_list",
        description="List governed 1080x1440 Xiaohongshu HTML cards from mart.research_card_artifacts.",
        annotations=_TOOL_POLICIES["library_cards_list"].annotations(),
    )
    def library_cards_list(request: LibraryCardsListToolRequest | None = None) -> ResearchCardListResponse:
        req = request or LibraryCardsListToolRequest()
        return list_research_cards(
            resolve_mcp_access_context(),
            card_kind=req.card_kind,
            universe=req.universe,
            limit=req.limit,
            offset=req.offset,
            database_url=database_url,
        )

    @server.tool(
        name="library_card_export",
        description="Render a versioned 1080x1440 research card via the unified OpenAPI/MCP card service.",
        annotations=_TOOL_POLICIES["library_card_export"].annotations(),
    )
    def library_card_export(request: LibraryCardExportToolRequest | None = None) -> CardExportResponse:
        req = request or LibraryCardExportToolRequest()
        try:
            return export_or_render_card(
                resolve_mcp_access_context(),
                CardExportRequest(
                    card_kind=req.card_kind,
                    universe=req.universe,
                    issuer_id=req.issuer_id,
                    cutoff=req.cutoff,
                    convention=req.convention,
                    preset=req.preset,
                    page=req.page,
                    title=req.title,
                    format=req.format,
                    persist=getattr(active_research, "_database_url", None) is not None and req.persist,
                ),
                research_repo=active_research,
            )
        except (LookupError, ValueError) as exc:
            raise ToolError(str(exc)) from None

    @server.tool(
        name="library_documents_list",
        description="List owner-scoped research documents and archived cards from app.research_documents.",
        annotations=_TOOL_POLICIES["library_documents_list"].annotations(),
    )
    def library_documents_list(request: LibraryDocumentsListToolRequest | None = None) -> DocumentListResponse:
        req = request or LibraryDocumentsListToolRequest()
        return list_documents(
            resolve_mcp_access_context(),
            limit=req.limit,
            before_created_at=req.before_created_at,
            before_document_id=req.before_document_id,
        )

    @server.tool(
        name="library_document_create",
        description="Persist an owner-scoped research document revision in app.research_documents and S3.",
        annotations=_TOOL_POLICIES["library_document_create"].annotations(),
    )
    def library_document_create(request: LibraryDocumentCreateToolRequest) -> CreateDocumentResponse:
        return create_document(
            resolve_mcp_access_context(),
            source_artifact_id=request.source_artifact_id,
            content_bytes=request.content.encode("utf-8"),
            content_type=request.content_type,
        )

    @server.tool(
        name="library_document_detail",
        description="Read an owner-scoped research document's revisions and latest content.",
        annotations=_TOOL_POLICIES["library_document_detail"].annotations(),
    )
    def library_document_detail(request: LibraryDocumentDetailToolRequest) -> DocumentDetailResponse:
        detail = get_document_detail(resolve_mcp_access_context(), document_id=request.document_id)
        if detail is None:
            raise ToolError("document_not_found")
        return detail
