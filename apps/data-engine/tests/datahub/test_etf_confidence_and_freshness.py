"""Focused regression tests for #2067: per-node freshness, fund consolidation filters, and canonical fund ranking."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from data_engine.datahub.capture_core import fund_consolidation
from data_engine.datahub.capture_core import metric_node_values as mnv
from factors.panel import (
    EXPR_GPPE_UNIFORM_CHARGE_V0,
    EXPR_PRICE_TO_SALES,
    GPPE_V0_SPEC,
    PANEL_METRICS,
    IssuerClass,
)
from factors.snapshot_inputs import (
    CellQualityInput,
    CoreSnapshotInput,
    GppeV0Definition,
    MarketValueComponent,
    MetricAvailability,
    MetricFreshness,
    MetricInput,
    OperatingBranch,
)
from llm_service.mcp.entities import EntitiesHoldingsToolRequest
from llm_service.services import entities_service
from truealpha_contracts.execution import InputEvidenceStatus
from truealpha_runtime.research_report_mart import MartResearchReadRepository

pytestmark = pytest.mark.contract

_OBS = [f"normalized-observation:{i:064x}" for i in range(1, 5)]


def _metric(
    name: str,
    val: str,
    *,
    obs: str,
    freshness: MetricFreshness = MetricFreshness.FRESH,
    confidence: str = "0.90",
) -> MetricInput:
    return MetricInput(
        input_id=obs,
        metric=name,
        value=Decimal(val),
        confidence=Decimal(confidence),
        knowable_at=datetime(2026, 2, 1, tzinfo=UTC),
        freshness=freshness,
        availability=MetricAvailability.AVAILABLE,
    )


def _snapshot_with_stale_price_only() -> CoreSnapshotInput:
    """Snapshot where price is STALE while GPPE leaves (gross_profit, total_assets, headcount) are FRESH."""
    cutoff = datetime(2026, 4, 1, tzinfo=UTC)
    return CoreSnapshotInput(
        snapshot_id=f"topt-core-snapshot:{'a' * 64}",
        run_id=f"capture-run:{'b' * 64}",
        release_manifest_id=f"release-manifest:{'c' * 64}",
        universe_id="universe:sp500-us-2026-04-01",
        universe_version="2026-04-01",
        universe_sha256="d" * 64,
        cutoff=cutoff,
        issuer_id="issuer:cik:0000320193",
        instrument_id="instrument:1",
        listing_id="listing:xnas:test",
        operating_branch=OperatingBranch.NON_FINANCIAL,
        observation_ids=tuple(_OBS),
        cell_inputs=(
            CellQualityInput(
                input_id=_OBS[0], confidence=Decimal("0.90"), knowable_at=cutoff, freshness=MetricFreshness.FRESH
            ),
            CellQualityInput(
                input_id=_OBS[1], confidence=Decimal("0.90"), knowable_at=cutoff, freshness=MetricFreshness.FRESH
            ),
            CellQualityInput(
                input_id=_OBS[2], confidence=Decimal("0.90"), knowable_at=cutoff, freshness=MetricFreshness.FRESH
            ),
            CellQualityInput(
                input_id=_OBS[3], confidence=Decimal("0.90"), knowable_at=cutoff, freshness=MetricFreshness.STALE
            ),
        ),
        gross_profit=_metric("gross_profit", "1000", obs=_OBS[0], freshness=MetricFreshness.FRESH),
        total_assets=_metric("total_assets", "2000", obs=_OBS[1], freshness=MetricFreshness.FRESH),
        headcount=_metric("headcount", "10", obs=_OBS[2], freshness=MetricFreshness.FRESH),
        revenue=_metric("revenue", "5000", obs=_OBS[0], freshness=MetricFreshness.FRESH),
        pre_provision_profit=None,
        market_value_components=(
            MarketValueComponent(
                instrument_id="instrument:1",
                listing_id="listing:xnas:test",
                market_price=_metric("market_price", "50", obs=_OBS[3], freshness=MetricFreshness.STALE),
                shares_outstanding=_metric("shares_outstanding", "100", obs=_OBS[2], freshness=MetricFreshness.FRESH),
            ),
        ),
    )


def test_per_node_freshness_isolates_gppe_from_unrelated_stale_price(monkeypatch: pytest.MonkeyPatch) -> None:
    inserted: list[dict[str, Any]] = []
    monkeypatch.setattr(mnv, "_insert_metric_node_value", lambda _conn, **kw: inserted.append(kw) or 1)

    fi = _snapshot_with_stale_price_only()
    gppe_def = GppeV0Definition(risk_free_rate=Decimal("0.04"))
    periods = {fi.listing_id: (date(2025, 12, 31), date(2025, 12, 31), None)}
    evidences = {fi.listing_id: InputEvidenceStatus.VERIFIED}

    # 1. _materialize_panel_leaves
    mnv._materialize_panel_leaves(
        object(),  # type: ignore[arg-type]
        metrics=PANEL_METRICS,
        factor_input=fi,
        issuer_class=IssuerClass.NON_FINANCIAL,
        gppe_definition=gppe_def,
        financial_payload={},
        periods=periods[fi.listing_id],
        freshness=mnv._snapshot_freshness(fi),
        base_confidence=Decimal("0.90"),
        source_evidence=InputEvidenceStatus.VERIFIED,
    )
    by_key = {row["node_key"]: row for row in inserted}
    assert by_key["gross_profit"]["freshness"] is MetricFreshness.FRESH
    assert by_key["price"]["freshness"] is MetricFreshness.STALE
    assert by_key["market_cap"]["freshness"] is MetricFreshness.STALE
    assert "stale_input" in by_key["market_cap"]["reason_codes"]

    # 2. _materialize_issuer_tree (GPPE tree consumes gross_profit, total_assets, headcount -> FRESH)
    inserted.clear()
    mnv._materialize_issuer_tree(
        object(),  # type: ignore[arg-type]
        metrics=PANEL_METRICS,
        tree=GPPE_V0_SPEC,
        tree_sha256="0" * 64,
        factor_input=fi,
        issuer_class=IssuerClass.NON_FINANCIAL,
        gppe_definition=gppe_def,
        financial_payload={},
        periods=periods[fi.listing_id],
        freshness=mnv._snapshot_freshness(fi),
        base_confidence=Decimal("0.90"),
        source_evidence=InputEvidenceStatus.VERIFIED,
    )
    tree_by_key = {row["node_key"]: row for row in inserted}
    gppe_row = tree_by_key["gppe_uniform_charge_v0"]
    assert gppe_row["freshness"] is MetricFreshness.FRESH
    assert gppe_row["availability"] == "available"
    assert gppe_row["reason_codes"] == []
    assert gppe_row["value"] is not None

    # 3. _materialize_extra_expressions (price_to_sales is STALE; gppe_uniform_charge_v0 stays FRESH)
    inserted.clear()
    mnv._materialize_extra_expressions(
        object(),  # type: ignore[arg-type]
        factor_inputs=(fi,),
        gppe_definition=gppe_def,
        periods_by_listing=periods,
        evidence_by_listing=evidences,
        financial_by_listing={},
        metrics=PANEL_METRICS,
        extra_expressions={
            "gppe_uniform_charge_v0": EXPR_GPPE_UNIFORM_CHARGE_V0,
            "price_to_sales": EXPR_PRICE_TO_SALES,
        },
    )
    extra_by_key = {row["node_key"]: row for row in inserted}
    assert extra_by_key["gppe_uniform_charge_v0"]["freshness"] is MetricFreshness.FRESH
    assert extra_by_key["gppe_uniform_charge_v0"]["availability"] == "available"
    assert extra_by_key["price_to_sales"]["freshness"] is MetricFreshness.STALE
    assert extra_by_key["price_to_sales"]["availability"] == "unavailable"
    assert extra_by_key["price_to_sales"]["reason_codes"] == ["stale_input"]


def test_fund_consolidation_filters_non_deciding_mnv_rows() -> None:
    normalized = " ".join(fund_consolidation._LINES_SQL.lower().split())
    assert "mnv.availability_status in ('available', 'low_confidence')" in normalized
    assert "mnv.value is not null" in normalized
    assert "mnv.period desc" in normalized
    assert "node_key = 'price_to_sales'" in normalized
    assert "node_key = 'price_to_gross_profit'" in normalized
    assert "coalesce(mnv.confidence, 0) as confidence" not in normalized
    assert "coalesce(mnv.ps_confidence, nullif(mnv.confidence, 0))" in normalized


def test_load_etf_subject_sql_ranks_canonical_uuid_above_legacy_series(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[str, Any]] = []

    class _FakeConn:
        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def execute(self, sql: str, params: Any = None) -> Any:
            captured.append((" ".join(sql.lower().split()), params))
            return self

        def fetchone(self) -> None:
            return None

    import psycopg

    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _FakeConn())
    repo = MartResearchReadRepository(
        database_url="postgresql://unused",
        strategy_repository=object(),  # type: ignore[arg-type]
        issuer_modules=object(),  # type: ignore[arg-type]
    )
    repo._load_etf_subject("etf:series:S000101292", datetime(2026, 4, 1, tzinfo=UTC))
    query_sql = next(sql for sql, _ in captured if "from mart.fund_virtual_company f" in sql)
    assert "left join mart.entity_identity ei on ei.entity_id::text = f.fund_id" in query_sql
    assert "(ei.entity_id is not null) desc, (not starts_with(f.fund_id, 'etf:series:')) desc" in query_sql


def test_entities_holdings_request_defaults_none_and_matches_legacy_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    assert EntitiesHoldingsToolRequest().fund_id is None

    canonical_uuid = "11111111-2222-3333-4444-555555555555"

    class _FakeCur:
        def __init__(self) -> None:
            self._rows: list[dict[str, Any]] = []

        def execute(self, sql: str, _params: Any = None) -> None:
            if "from mart.capture_runs" in sql:
                self._rows = []
            elif "from mart.fund_virtual_company" in sql:
                self._rows = [{"fund_id": canonical_uuid, "confidence": "0.88", "availability_status": "available"}]
            elif "from mart.fund_holdings_coverage_by_run" in sql:
                self._rows = [
                    {"fund_id": canonical_uuid, "total_weight_pct": "100.00", "resolved_weight_pct": "100.00"}
                ]
            else:
                self._rows = [
                    {
                        "fund_id": canonical_uuid,
                        "fund_name": "Invesco QQQ",
                        "fund_legacy_id": "etf:series:S000101292",
                        "fund_ticker": "QQQ",
                        "report_period": "2026-09-30",
                        "holding_name": "Apple Inc",
                        "ticker": "AAPL",
                        "weight_pct": "8.00",
                    }
                ]

        def fetchone(self) -> dict[str, Any] | None:
            return self._rows[0] if self._rows else None

        def fetchall(self) -> list[dict[str, Any]]:
            return self._rows

    monkeypatch.setattr(
        entities_service, "resolve_governed_head_run_id", lambda *_a, **_k: ("capture-run:" + "a" * 64, None)
    )
    monkeypatch.setattr(entities_service, "with_mart_readonly", lambda fn, **_k: fn(_FakeCur()))

    resp = entities_service.get_fund_valuations(fund_id="etf:series:S000101292", database_url="postgresql://unused")
    assert [f.fund_id for f in resp.funds] == [canonical_uuid]
