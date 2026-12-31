"""Entities OpenAPI 3.1 endpoints (`/api/v1/entities/*`)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from truealpha_runtime.access import AccessContext

from llm_service.api.v1._deps import require_access_context, require_principal
from llm_service.services.entities_service import (
    AnalystRatings,
    EntityDetailResponse,
    FundValuationsResponse,
    IssuerModuleUnavailable,
    SupplyChainExposure,
    ThemesResponse,
    TraceResponse,
    get_entity_detail,
    get_fund_valuations,
    get_themes_overview,
    get_trace,
    load_analyst_ratings,
    load_supply_chain_exposure,
)

router = APIRouter(prefix="/api/v1/entities", tags=["entities"], dependencies=[Depends(require_principal)])


@router.get("/holdings", response_model=FundValuationsResponse, operation_id="entities_holdings")
def holdings(
    fund_id: str | None = Query(default=None),
) -> FundValuationsResponse:
    return get_fund_valuations(fund_id=fund_id)


@router.get("/themes", response_model=ThemesResponse, operation_id="entities_themes")
def themes(
    theme_id: str | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1, le=500),
) -> ThemesResponse:
    return get_themes_overview(theme_id=theme_id, limit=limit)


@router.get("/trace", response_model=TraceResponse, operation_id="entities_trace")
def trace(
    issuer_id: str = Query(..., min_length=1),
    cutoff: str | None = Query(default=None),
    node_key: str | None = Query(default=None),
    context: AccessContext = Depends(require_access_context),
) -> TraceResponse:
    return get_trace(context, issuer_id=issuer_id, cutoff=cutoff, node_key=node_key)


@router.get(
    "/{issuer_id}/supply-chain",
    response_model=SupplyChainExposure | IssuerModuleUnavailable,
    operation_id="entities_supply_chain",
)
def supply_chain(
    issuer_id: str,
) -> SupplyChainExposure | IssuerModuleUnavailable:
    return load_supply_chain_exposure(issuer_id=issuer_id)


@router.get(
    "/{issuer_id}/analyst-ratings",
    response_model=AnalystRatings | IssuerModuleUnavailable,
    operation_id="entities_analyst_ratings",
)
def analyst_ratings(
    issuer_id: str,
) -> AnalystRatings | IssuerModuleUnavailable:
    return load_analyst_ratings(issuer_id=issuer_id)


@router.get("/{issuer_id}", response_model=EntityDetailResponse, operation_id="entities_detail")
def entity_detail(
    issuer_id: str,
    convention: str | None = Query(default=None),
    context: AccessContext = Depends(require_access_context),
) -> EntityDetailResponse:
    return get_entity_detail(context, issuer_id=issuer_id, convention=convention)
