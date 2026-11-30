"""Unit tests for #1744: materialized XHS card parity (sections, ranking pagination, and ETF cards)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from data_engine.datahub import research_card_artifacts as mod
from truealpha_contracts.execution import AvailabilityStatus
from truealpha_runtime.research_cards import CardKind, CardSubject, ClaimClass
from truealpha_runtime.research_report import ReportSectionKind


def test_materialize_head_research_cards_enriches_paginates_ranking_and_includes_etf(monkeypatch: Any) -> None:
    cutoff = datetime(2026, 9, 30, 0, 0, tzinfo=UTC)
    seen_requests: list[Any] = []
    persisted: list[tuple[str, Any]] = []

    class _FakeReport:
        def __init__(self, kind: str, subject_ids: list[str]) -> None:
            self.report_id = f"report:{kind}"
            self.cutoff_at = cutoff
            self.subjects = [SimpleNamespace(subject_id=sid) for sid in subject_ids]
            self.sections = ()

    def _fake_build_report(req: Any, _repo: Any, *, context: Any = None) -> _FakeReport:
        seen_requests.append(req)
        if req.target_entity_ids == ("theme:large_model_value",):
            return _FakeReport("ranking", [f"issuer:{i}" for i in range(6)])
        if req.target_entity_ids == ("etf:qqq",):
            return _FakeReport("etf", ["etf:qqq"])
        return _FakeReport("company", list(req.target_entity_ids))

    def _make_subject(sid: str) -> CardSubject:
        return CardSubject(
            subject_id=sid,
            display_name=sid,
            ticker=sid.upper(),
            availability=AvailabilityStatus.AVAILABLE,
            claim_class=ClaimClass.RESEARCH_HYPOTHESIS,
            metrics=(),
        )

    def _fake_build_card(report: _FakeReport, card_kind: CardKind) -> mod.ResearchCard:
        return mod.ResearchCard(
            card_kind=card_kind,
            title=f"Title {card_kind.value}",
            cutoff_at=cutoff,
            generated_from_report_id=report.report_id,
            research_risk_note="Research output only.",
            source_attribution="fixture",
            subjects=tuple(_make_subject(s.subject_id) for s in report.subjects),
        )

    class _FakeResult:
        def __init__(self, *, fetchone_val: Any = None, fetchall_val: Any = None) -> None:
            self._one = fetchone_val
            self._all = fetchall_val or []

        def fetchone(self) -> Any:
            return self._one

        def fetchall(self) -> list[Any]:
            return self._all

    class _FakeConn:
        def execute(self, sql: str, _params: Any = None) -> _FakeResult:
            if "from mart.fund_virtual_company" in sql:
                return _FakeResult(fetchall_val=[("etf:qqq",)])
            if "select 1 from mart.research_card_artifacts" in sql:
                return _FakeResult(fetchone_val=None)
            return _FakeResult()

    monkeypatch.setattr(mod, "MartResearchReadRepository", lambda **_k: object())
    monkeypatch.setattr(mod, "build_research_report", _fake_build_report)
    monkeypatch.setattr(mod, "build_card", _fake_build_card)
    monkeypatch.setattr(mod, "build_strategy_context_from_report", lambda _r, **_k: None)
    monkeypatch.setattr(mod, "enrich_card_metadata", lambda card, _r, **_k: card)
    monkeypatch.setattr(
        mod,
        "generate_xhs_card_html",
        lambda *_a, **_k: SimpleNamespace(
            html="<html></html>",
            render_mode="model_glm",
            model="glm-4.5",
            invocation_id="inv:1",
            prompt_sha256="a" * 64,
        ),
    )
    monkeypatch.setattr(
        mod,
        "persist_card_artifact",
        lambda _conn, **kw: persisted.append((kw["subject_key"], kw["card"])),
    )

    counts = mod.materialize_head_research_cards(
        _FakeConn(),
        run_id="capture-run:" + "a" * 64,
        cutoff=cutoff,
        universe="qqq",
        max_entities=2,
    )

    assert counts == {"written": 4, "model_glm": 4, "failed": 0}
    # 1 ranking + 2 companies + 1 ETF = 4 requests, all with explicit section_kinds and strategy_id
    assert len(seen_requests) == 4
    assert seen_requests[0].section_kinds == (
        ReportSectionKind.VALUATION,
        ReportSectionKind.STRATEGY_SUMMARY,
        ReportSectionKind.RANKING,
    )
    assert seen_requests[0].strategy_id == "large_model_value_v0"
    assert seen_requests[1].section_kinds == (
        ReportSectionKind.OPERATING_EFFICIENCY,
        ReportSectionKind.VALUATION,
        ReportSectionKind.STRATEGY_SUMMARY,
    )
    assert seen_requests[3].section_kinds == (
        ReportSectionKind.ETF_VIRTUAL_COMPANY,
        ReportSectionKind.VALUATION,
    )

    # Ranking card was paginated to <= 4 subjects, and ETF card was materialized.
    ranking_card = persisted[0][1]
    assert ranking_card.card_kind == CardKind.RANKING
    assert len(ranking_card.subjects) == 4
    assert ranking_card.series_index == 1
    assert persisted[3][0] == "etf:qqq"
    assert persisted[3][1].card_kind == CardKind.ETF
