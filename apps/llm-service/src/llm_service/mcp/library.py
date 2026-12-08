"""Library MCP tools (`library_report`, `library_card_export`, `library_documents_list`, `library_document_create`, `library_document_detail`)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Literal

from mcp.server.fastmcp import FastMCP
from truealpha_runtime.research_cards import CardKind, ResearchCard
from truealpha_runtime.research_report import (
    ReportSectionKind,
    ResearchReadPort,
    ResearchReportKind,
    ResearchReportRequest,
)
from truealpha_runtime.research_report_mart import MartResearchReadRepository

from llm_service.mcp._policy import _TOOL_POLICIES, _ToolModel
from llm_service.services.auth_service import resolve_mcp_access_context
from llm_service.services.library_service import (
    CardExportRequest,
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
    report_kind: ResearchReportKind
    target_entity_ids: tuple[str, ...]
    cutoff_at: datetime
    section_kinds: tuple[ReportSectionKind, ...] = ()
    strategy_id: str | None = None
    title: str | None = None
    format: Literal["json", "markdown"] = "json"


class LibraryCardsListToolRequest(_ToolModel):
    card_kind: CardKind | None = None
    universe: str | None = None
    limit: int | None = None
    offset: int = 0


class LibraryCardExportToolRequest(_ToolModel):
    report_kind: ResearchReportKind
    target_entity_ids: tuple[str, ...]
    cutoff_at: datetime
    card_kind: CardKind
    section_kinds: tuple[ReportSectionKind, ...] = ()
    strategy_id: str | None = None
    style_preset: str | None = None
    page: int | None = None
    title: str | None = None
    format: Literal["html", "json"] = "html"
    persist: bool = False


class LibraryDocumentsListToolRequest(_ToolModel):
    limit: int | None = None
    before_created_at: str | None = None
    before_document_id: str | None = None


class LibraryDocumentCreateToolRequest(_ToolModel):
    source_artifact_id: str
    content: str
    content_type: str = "text/plain; charset=utf-8"


class LibraryDocumentDetailToolRequest(_ToolModel):
    document_id: str


def _card_report_request(request: LibraryCardExportToolRequest) -> ResearchReportRequest:
    report_kind = request.report_kind
    if (
        request.card_kind is CardKind.RANKING
        and report_kind is ResearchReportKind.COMPANY
        and all(t.strip().lower().startswith("theme:") for t in request.target_entity_ids if t.strip())
    ):
        report_kind = ResearchReportKind.THEME_RANKING
    section_kinds = () if request.section_kinds == (ReportSectionKind.RANKING,) else request.section_kinds
    return ResearchReportRequest(
        report_kind=report_kind,
        target_entity_ids=request.target_entity_ids,
        cutoff_at=request.cutoff_at,
        section_kinds=section_kinds,
        strategy_id=request.strategy_id,
        title=request.title,
    )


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
    def library_report(request: LibraryReportToolRequest) -> LibraryReportResponse:
        return build_library_report(
            resolve_mcp_access_context(),
            report_kind=request.report_kind,
            target_entity_ids=request.target_entity_ids,
            cutoff_at=request.cutoff_at,
            section_kinds=request.section_kinds,
            strategy_id=request.strategy_id,
            title=request.title,
            output_format=request.format,
            research_repo=active_research,
        )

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
    def library_card_export(request: LibraryCardExportToolRequest) -> ResearchCard:
        report_req = _card_report_request(request)
        exported = export_or_render_card(
            resolve_mcp_access_context(),
            CardExportRequest(
                card_kind=request.card_kind,
                issuer_id=report_req.target_entity_ids[0] if report_req.target_entity_ids else None,
                cutoff=report_req.cutoff_at.isoformat(),
                preset=request.style_preset,
                page=request.page,
                title=request.title,
                format=request.format,
                persist=getattr(active_research, "_database_url", None) is not None and request.persist,
            ),
            research_repo=active_research,
            report_request=report_req,
        )
        return ResearchCard.model_validate_json(
            json.dumps({**exported.card, "rendered_html": exported.rendered_html, "document_id": exported.document_id})
        )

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
    def library_document_detail(request: LibraryDocumentDetailToolRequest) -> DocumentDetailResponse | None:
        return get_document_detail(resolve_mcp_access_context(), document_id=request.document_id)
