"""Library OpenAPI 3.1 endpoints (`/api/v1/library/*`)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from truealpha_runtime.access import AccessContext
from truealpha_runtime.research_cards import CardKind
from truealpha_runtime.research_report import ReportSectionKind, ResearchReportKind

from llm_service.api.v1._deps import require_access_context, require_principal
from llm_service.services.library_service import (
    CardExportRequest,
    CardExportResponse,
    CreateDocumentRequest,
    CreateDocumentResponse,
    DeleteDocumentResponse,
    DocumentDetailResponse,
    DocumentListResponse,
    LibraryReportResponse,
    ResearchCardListResponse,
    build_library_report,
    create_document,
    delete_document,
    export_or_render_card,
    get_document_detail,
    list_documents,
    list_research_cards,
)

router = APIRouter(prefix="/api/v1/library", tags=["library"], dependencies=[Depends(require_principal)])


@router.get("/reports", response_model=LibraryReportResponse, operation_id="library_report")
def reports(
    report_kind: ResearchReportKind = Query(default=ResearchReportKind.THEME_RANKING),
    target_entity_ids: list[str] = Query(default=["theme:large_model_value"]),
    cutoff_at: datetime | None = Query(default=None),
    section_kinds: list[ReportSectionKind] = Query(default=[]),
    strategy_id: str | None = Query(default=None),
    title: str | None = Query(default=None),
    format: Literal["json", "markdown"] = Query(default="json"),
    context: AccessContext = Depends(require_access_context),
) -> LibraryReportResponse:
    try:
        return build_library_report(
            context,
            report_kind=report_kind,
            target_entity_ids=tuple(target_entity_ids),
            cutoff_at=cutoff_at,
            section_kinds=tuple(section_kinds),
            strategy_id=strategy_id,
            title=title,
            output_format=format,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from None


@router.get("/cards", response_model=ResearchCardListResponse, operation_id="library_cards_list")
def cards_list(
    card_kind: CardKind | None = Query(default=None),
    universe: str | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    context: AccessContext = Depends(require_access_context),
) -> ResearchCardListResponse:
    return list_research_cards(
        context,
        card_kind=card_kind,
        universe=universe,
        limit=limit,
        offset=offset,
    )


@router.post("/cards/export", response_model=CardExportResponse, operation_id="library_card_export")
def export_card(
    payload: CardExportRequest,
    context: AccessContext = Depends(require_access_context),
) -> CardExportResponse:
    try:
        return export_or_render_card(context, payload)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from None


@router.get("/documents", response_model=DocumentListResponse, operation_id="library_documents_list")
def documents_list(
    limit: int | None = Query(default=None, ge=1, le=200),
    before_created_at: str | None = Query(default=None),
    before_document_id: str | None = Query(default=None),
    context: AccessContext = Depends(require_access_context),
) -> DocumentListResponse:
    try:
        return list_documents(
            context,
            limit=limit,
            before_created_at=before_created_at,
            before_document_id=before_document_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None


@router.post(
    "/documents", response_model=CreateDocumentResponse, status_code=201, operation_id="library_document_create"
)
def documents_create(
    payload: CreateDocumentRequest,
    context: AccessContext = Depends(require_access_context),
) -> CreateDocumentResponse:
    try:
        return create_document(
            context,
            source_artifact_id=payload.source_artifact_id,
            content_bytes=payload.content.encode("utf-8"),
            content_type=payload.content_type,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None


@router.get("/documents/{document_id}", response_model=DocumentDetailResponse, operation_id="library_document_detail")
def documents_detail(
    document_id: str,
    context: AccessContext = Depends(require_access_context),
) -> DocumentDetailResponse:
    detail = get_document_detail(context, document_id=document_id)
    if detail is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="document_not_found")
    return detail


@router.delete(
    "/documents/{document_id}", response_model=DeleteDocumentResponse, operation_id="library_document_delete"
)
def documents_delete(
    document_id: str,
    context: AccessContext = Depends(require_access_context),
) -> DeleteDocumentResponse:
    deleted = delete_document(context, document_id=document_id)
    if deleted is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="document_not_found")
    return deleted
