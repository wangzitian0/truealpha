"""Focused unit tests for #2072: uniform head freshness and confidence metadata on /research/* DTOs."""

from __future__ import annotations

from typing import Any

import pytest
from llm_service.services import auth_service, entities_service, panel_service, strategy_service
from llm_service.services._mart import HeadFreshnessMixin

pytestmark = pytest.mark.deps


def test_research_responses_share_head_freshness_mixin() -> None:
    for model_cls in (
        panel_service.PanelCoverageResponse,
        strategy_service.RankingsResponse,
        entities_service.ThemesResponse,
        entities_service.FundValuationsResponse,
        entities_service.EntityDetailResponse,
    ):
        assert issubclass(model_cls, HeadFreshnessMixin)
        for field in ("governed", "head_age_hours", "head_limit_hours", "head_freshness", "cutoff_at"):
            assert field in model_cls.model_fields


def test_fund_valuations_wires_confidence_and_head_freshness(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeCur:
        def __init__(self) -> None:
            self._rows: list[dict[str, Any]] = []
            self._one: dict[str, Any] | None = None

        def execute(self, sql: str, _params: Any = None) -> None:
            self._one = None
            if "from mart.served_head h" in sql and "mart.fund_holdings_valuation_by_run" not in sql:
                self._one = {
                    "run_id": "capture-run:1",
                    "age_hours": 12.5,
                    "limit_hours": 72.0,
                    "freshness": "fresh",
                }
                self._rows = []
            elif "from mart.fund_virtual_company" in sql:
                self._rows = [
                    {
                        "fund_id": "etf:QQQ",
                        "fund_name": "Invesco QQQ",
                        "cutoff": "2026-09-30T00:00:00Z",
                        "valued_weight_pct": "10.00",
                        "weighted_valuation_gap": "0.18",
                        "valuation_basis": "price_to_sales",
                        "valued_lines": 1,
                        "confidence": "0.84",
                        "availability_status": "available",
                        "source_evidence_status": "verified",
                        "reason_codes": ["some_holding_missing_gp"],
                    }
                ]
            elif "from mart.fund_holdings_coverage" in sql:
                self._rows = [{"fund_id": "etf:QQQ", "total_weight_pct": "10.00", "resolved_weight_pct": "10.00"}]
            else:
                self._rows = [
                    {
                        "fund_id": "etf:QQQ",
                        "fund_name": "Invesco QQQ",
                        "report_period": "2026-09-30",
                        "holding_name": "Apple Inc",
                        "ticker": "AAPL",
                        "weight_pct": "10.00",
                        "current_ps": "6.0",
                        "target_ps_midpoint": "7.2",
                        "current_pgp": None,
                        "target_pgp_midpoint": None,
                        "valuation_gap": "0.20",
                        "tier": "high",
                        "availability": "available",
                    }
                ]

        def fetchall(self) -> list[dict[str, Any]]:
            return self._rows

        def fetchone(self) -> dict[str, Any] | None:
            return self._one

    monkeypatch.setattr(entities_service, "resolve_governed_head_run_id", lambda _cur, _pred: ("capture-run:1", None))
    monkeypatch.setattr(entities_service, "with_mart_readonly", lambda fn, **_kw: fn(_FakeCur()))

    resp = entities_service.get_fund_valuations(database_url="postgresql://unused")
    assert resp.governed is True
    assert resp.head_age_hours == 12.5
    assert resp.head_limit_hours == 72.0
    assert resp.head_freshness == "fresh"
    assert resp.cutoff_at == "2026-09-30"
    assert len(resp.funds) == 1
    assert resp.funds[0].confidence == "0.84"
    assert resp.funds[0].reason_codes == ["some_holding_missing_gp"]


def test_themes_overview_and_entity_detail_populate_head_freshness(monkeypatch: pytest.MonkeyPatch) -> None:
    class _ThemesCur:
        def __init__(self) -> None:
            self._rows: list[dict[str, Any]] = []
            self._one: dict[str, Any] | None = None

        def execute(self, sql: str, _params: Any = None) -> None:
            self._rows = []
            self._one = None
            if "from mart.issuer_theme_purity p" in sql and "group by run_id" in sql:
                self._one = {"run_id": "capture-run:theme-1", "cutoff": "2026-10-01T00:00:00Z"}
            elif "count(*)::int as unvisited" in sql:
                self._one = {"unvisited": 2}
            elif "from mart.served_head" in sql:
                self._one = {
                    "run_id": "capture-run:theme-1",
                    "age_hours": 6.0,
                    "limit_hours": 48.0,
                    "freshness": "fresh",
                }
            elif "from mart.issuer_theme_purity" in sql:
                self._rows = [
                    {
                        "theme_id": "ai-infra",
                        "theme": "AI Infrastructure",
                        "definition_version": "v1",
                        "definition_sha256": "a" * 64,
                        "cutoff": "2026-10-01T00:00:00+00:00",
                        "issuer_id": "issuer:1",
                        "theme_share": "0.50",
                        "consolidated_revenue": "100",
                        "in_theme_revenue": "50",
                        "out_of_theme_revenue": "50",
                        "unclassified_revenue": "0",
                        "partition_residual": "0",
                        "segments": 2,
                        "confidence": "0.75",
                        "reason_codes": ["segment_residual_above_threshold"],
                        "extractor": "lane:sec:v1",
                        "availability_status": "low_confidence",
                        "source_evidence_status": "verified",
                        "period_end": "2026-09-30",
                    }
                ]

        def fetchall(self) -> list[dict[str, Any]]:
            return self._rows

        def fetchone(self) -> dict[str, Any] | None:
            return self._one

    monkeypatch.setattr(entities_service, "with_mart_readonly", lambda fn, **_kw: fn(_ThemesCur()))
    themes = entities_service.get_themes_overview(database_url="postgresql://unused")
    assert themes.governed is True
    assert themes.head_age_hours == 6.0
    assert themes.head_limit_hours == 48.0
    assert themes.head_freshness == "fresh"
    assert themes.cutoff_at == "2026-10-01T00:00:00Z"

    class _EntityCur:
        def __init__(self) -> None:
            self._sql = ""

        def execute(self, sql: str, _params: Any = None) -> None:
            self._sql = sql

        def fetchall(self) -> list[dict[str, Any]]:
            if "from mart.issuer_theme_purity" in self._sql:
                return [
                    {
                        "theme_id": "ai-infra",
                        "theme": "AI Infrastructure",
                        "theme_share": "0.50",
                        "in_theme_revenue": "50",
                        "consolidated_revenue": "100",
                        "segments": 2,
                        "confidence": "0.75",
                        "availability_status": "low_confidence",
                        "reason_codes": ["segment_residual_above_threshold"],
                        "source_evidence_status": "verified",
                    }
                ]
            return []

        def fetchone(self) -> dict[str, Any] | None:
            if "from mart.strategy_decisions" in self._sql:
                return {
                    "issuer_id": "issuer:cik:0000320193",
                    "strategy_run_id": "strategy-run:1",
                    "corpus_sha256": "a" * 64,
                    "cutoff_at": "2026-10-01T00:00:00Z",
                    "eligible": True,
                    "tier": "high",
                    "outcome": "eligible",
                    "head_age_hours": 10.0,
                    "head_limit_hours": 72.0,
                    "head_freshness": "fresh",
                    "head_governed": True,
                }
            return None

    monkeypatch.setattr(entities_service, "with_mart_readonly", lambda fn, **_kw: fn(_EntityCur()))
    monkeypatch.setattr(entities_service, "resolve_issuer_identity_from_cursor", lambda _cur, iid: ([iid], {}))
    ctx = auth_service.access_context_for(
        auth_service.PrincipalRecord(principal_id="p:1", tenant_id="t:1", principal_kind="member")
    )
    detail = entities_service.get_entity_detail(
        ctx, issuer_id="issuer:cik:0000320193", database_url="postgresql://unused"
    )
    assert detail.governed is True
    assert detail.head_age_hours == 10.0
    assert detail.head_limit_hours == 72.0
    assert detail.head_freshness == "fresh"
    assert detail.cutoff_at == "2026-10-01T00:00:00Z"
    assert detail.themes[0]["reason_codes"] == ["segment_residual_above_threshold"]
