"""Unit tests for #1744: materialized XHS card parity (sections, ranking pagination, and ETF cards)."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from data_engine.datahub import research_card_artifacts as mod
from truealpha_contracts.execution import AvailabilityStatus
from truealpha_runtime.research_cards import CardKind, CardSubject, ClaimClass
from truealpha_runtime.research_report import ReportSectionKind, ResearchReportKind
from truealpha_runtime.testing import isolated_test_database

pytestmark = pytest.mark.contract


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

    assert counts == {"written": 5, "model_glm": 5, "failed": 0, "skipped_existing": 0}
    # 1 ranking_report reused for ranking + strategy_summary, 2 companies, 1 ETF = 4 report builds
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

    # Ranking card was paginated to <= 4 subjects, strategy_summary and ETF cards were materialized.
    ranking_card = persisted[0][1]
    assert ranking_card.card_kind == CardKind.RANKING
    assert len(ranking_card.subjects) == 4
    assert ranking_card.series_index == 1
    assert persisted[1][0] == "theme:large_model_value"
    assert persisted[1][1].card_kind == CardKind.STRATEGY_SUMMARY
    assert persisted[4][0] == "etf:qqq"
    assert persisted[4][1].card_kind == CardKind.ETF


def test_materialize_head_research_cards_falls_back_to_governed_etf_head_and_records_red_verdict(
    monkeypatch: Any,
) -> None:
    import dagster as dg
    from data_engine.lanes import standards
    from data_engine.quality import nightly_verdicts

    equity_run = "capture-run:" + "b" * 64
    etf_run = "capture-run:" + "e" * 64
    cutoff = datetime(2026, 11, 30, 4, 26, tzinfo=UTC)
    etf_cutoff = datetime(2026, 11, 30, 1, 5, tzinfo=UTC)
    persisted_runs: list[tuple[str, str]] = []

    class _FakeReport:
        def __init__(self, kind: str, subject_ids: list[str], cut: datetime) -> None:
            self.report_id = f"report:{kind}"
            self.cutoff_at = cut
            self.subjects = [SimpleNamespace(subject_id=sid) for sid in subject_ids]
            self.sections = ()

    def _fake_build_report(req: Any, _repo: Any, *, context: Any = None) -> _FakeReport:
        if req.report_kind == ResearchReportKind.THEME_RANKING:
            return _FakeReport("ranking", ["company:1"], cutoff)
        if req.report_kind == ResearchReportKind.ETF:
            assert req.cutoff_at == etf_cutoff
            return _FakeReport("etf", ["etf:qqq"], etf_cutoff)
        return _FakeReport("company", list(req.target_entity_ids), cutoff)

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
            cutoff_at=report.cutoff_at,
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
        def execute(self, sql: str, params: Any = None) -> _FakeResult:
            if "join mart.served_head" in sql and "from mart.fund_virtual_company" in sql:
                return _FakeResult(fetchone_val=(etf_run,))
            if "from mart.fund_virtual_company" in sql:
                if params and params[0] == etf_run:
                    return _FakeResult(fetchall_val=[("fund-uuid-1", etf_cutoff)])
                return _FakeResult(fetchall_val=[])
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
            model="glm-5.3-flash",
            invocation_id="inv:2",
            prompt_sha256="b" * 64,
        ),
    )
    monkeypatch.setattr(
        mod,
        "persist_card_artifact",
        lambda _conn, **kw: persisted_runs.append((kw["run_id"], kw["subject_key"])),
    )

    counts = mod.materialize_head_research_cards(
        _FakeConn(),
        run_id=equity_run,
        cutoff=cutoff,
        universe="topt",
        max_entities=1,
    )
    assert counts == {"written": 4, "model_glm": 4, "failed": 0, "skipped_existing": 0}
    assert persisted_runs == [
        (equity_run, "theme:large_model_value"),
        (equity_run, "theme:large_model_value"),
        (equity_run, "company:1"),
        (etf_run, "fund-uuid-1"),
    ]

    # Verify standards.run_question_coverage is decoupled from synchronous LLM card generation (#2056).
    from data_engine.datahub import confidence_report, oracle_outcomes, question_coverage

    recorded: list[tuple[str, bool | None, str]] = []
    called_cards: list[str] = []
    monkeypatch.setattr(nightly_verdicts, "is_registered", lambda *_a, **_k: True)
    monkeypatch.setattr(
        nightly_verdicts,
        "record",
        lambda name, *, ran_at, ok, summary, run_id: recorded.append((name, ok, summary)),
    )
    monkeypatch.setattr(
        question_coverage,
        "compile_report",
        lambda *_a, **_k: {
            "universe_id": "universe:topt-us-2026-03-31",
            "run_id": equity_run,
            "cutoff": cutoff.isoformat(),
            "denominator": 20,
            "questions": {"q1": {"answered": 20, "denominator": 20, "missing": 0, "unavailable": {}}},
        },
    )
    monkeypatch.setattr(question_coverage, "persist", lambda *_a, **_k: "report:1")
    monkeypatch.setattr(question_coverage, "coverage_verdict_failure", lambda *_a, **_k: None)
    monkeypatch.setattr(confidence_report, "compile_report", lambda *_a, **_k: None)
    monkeypatch.setattr(oracle_outcomes, "record_oracle_outcomes_safely", lambda *_a, **_k: None)
    monkeypatch.setattr(
        mod,
        "materialize_head_research_cards",
        lambda *_a, **_k: (
            called_cards.append("called") or {"written": 0, "model_glm": 0, "failed": 0, "skipped_existing": 0}
        ),
    )

    class _DummyDbConn:
        def __enter__(self) -> _DummyDbConn:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def transaction(self) -> _DummyDbConn:
            return self

        def commit(self) -> None:
            return None

    monkeypatch.setattr(standards.db, "connect", lambda *_a, **_k: _DummyDbConn())
    ctx = dg.build_op_context()
    cfg = standards.StandardBackfillConfig(executed_at="2026-11-30T05:51:00+00:00", universe="topt")
    standards.run_question_coverage(ctx, cfg, "{}")

    assert called_cards == []
    assert len(recorded) == 1
    assert recorded[0][0] == "question_coverage@topt"
    assert recorded[0][1] is True


def test_cards_lane_records_research_cards_verdict_and_schedule(monkeypatch: Any) -> None:
    """lanes/cards owns full-head card materialization, independent research_cards verdict, and formal Dagster schedule (#2056)."""
    import dagster as dg
    from data_engine.lanes import cards
    from data_engine.quality import nightly_verdicts

    recorded: list[tuple[str, bool | None, str]] = []
    monkeypatch.setattr(nightly_verdicts, "is_registered", lambda *_a, **_k: True)
    monkeypatch.setattr(
        nightly_verdicts,
        "record",
        lambda name, *, ran_at, ok, summary, run_id: recorded.append((name, ok, summary)),
    )

    class _Conn:
        def __enter__(self) -> _Conn:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def commit(self) -> None:
            return None

    monkeypatch.setattr(cards.db, "connect", lambda: _Conn())
    # topt is the only scheduled universe here, so a topt run is the whole nightly check.
    every_scheduled = cards.scheduled_universe_names
    monkeypatch.setattr(cards, "scheduled_universe_names", lambda *_a: ("topt",))
    cutoff_iso = "2026-11-30T04:30:00+00:00"
    ctx = dg.build_op_context()
    full_cfg = cards.CardMaterializationConfig(executed_at=cutoff_iso, subject_key="*", universe="topt")

    # 1. No governed served head -> pending verdict (ok=None)
    monkeypatch.setattr(cards, "_resolve_head_for_cards", lambda *_a, **_k: None)
    cards.run_research_card_materialization_op(ctx, full_cfg)
    assert recorded == [("research_cards", None, "no governed served head")]

    monkeypatch.setattr(
        cards,
        "_resolve_head_for_cards",
        lambda *_a, **_k: ("capture-run:" + "a" * 64, datetime(2026, 9, 30, 0, 0, tzinfo=UTC)),
    )
    monkeypatch.setattr(cards, "fallback_existing_count", lambda *_a, **_k: 2)

    # 2. written=0 & failed>0 -> red verdict
    recorded.clear()
    monkeypatch.setattr(
        cards,
        "materialize_head_research_cards",
        lambda *_a, **_k: {"written": 0, "model_glm": 0, "failed": 4, "skipped_existing": 0},
    )
    cards.run_research_card_materialization_op(ctx, full_cfg)
    assert recorded[0][0] == "research_cards" and recorded[0][1] is False
    assert "written=0" in recorded[0][2] and "failed=4" in recorded[0][2] and "legacy_fallback=2" in recorded[0][2]

    # 3. >10% failure rate -> red verdict
    recorded.clear()
    monkeypatch.setattr(
        cards,
        "materialize_head_research_cards",
        lambda *_a, **_k: {"written": 8, "model_glm": 8, "failed": 2, "skipped_existing": 0},
    )
    cards.run_research_card_materialization_op(ctx, full_cfg)
    assert recorded[0][1] is False
    assert "failure rate 2/10 (20.0% > 10.0%)" in recorded[0][2]

    # 4. <=10% failure rate -> green verdict
    recorded.clear()
    monkeypatch.setattr(
        cards,
        "materialize_head_research_cards",
        lambda *_a, **_k: {"written": 19, "model_glm": 19, "failed": 1, "skipped_existing": 0},
    )
    cards.run_research_card_materialization_op(ctx, full_cfg)
    assert recorded[0][1] is True

    # 4b. skipped_existing is included in total denominator (w=0, s=19, f=1 => 1/20 = 5% <= 10% -> green)
    recorded.clear()
    monkeypatch.setattr(
        cards,
        "materialize_head_research_cards",
        lambda *_a, **_k: {"written": 0, "model_glm": 0, "failed": 1, "skipped_existing": 19},
    )
    cards.run_research_card_materialization_op(ctx, full_cfg)
    assert recorded[0][1] is True

    # 4c. pure 1302 / 429 capacity limits record pending (ok=None) instead of red
    recorded.clear()
    monkeypatch.setattr(
        cards,
        "materialize_head_research_cards",
        lambda *_a, **_k: {
            "written": 0,
            "model_glm": 0,
            "failed": 0,
            "skipped_existing": 0,
            "capacity_limited": 3,
        },
    )
    cards.run_research_card_materialization_op(ctx, full_cfg)
    assert recorded[0][0] == "research_cards" and recorded[0][1] is None
    assert "capacity-limited=3" in recorded[0][2]

    # 5. Single-card manual trigger does NOT overwrite nightly research_cards verdict
    recorded.clear()
    monkeypatch.setattr(
        cards,
        "materialize_single_research_card",
        lambda *_a, **_k: {"written": 1, "model_glm": 1, "failed": 0, "skipped_existing": 0},
    )
    single_cfg = cards.CardMaterializationConfig(executed_at=cutoff_iso, card_kind="company", subject_key="NVDA")
    cards.run_research_card_materialization_op(ctx, single_cfg)
    assert recorded == []

    # 6. Formal Dagster schedule emits ONE sequential full-head RunRequest per tick (#2056, #2068)
    from data_engine.environment_universes import scheduled_universe_names

    monkeypatch.setattr(cards, "scheduled_universe_names", every_scheduled)
    sched = cards._build_research_cards_schedule("staging")
    tick = datetime(2026, 11, 30, 4, 30, tzinfo=UTC)
    reqs = list(sched.evaluate_tick(dg.build_schedule_context(scheduled_execution_time=tick)).run_requests)
    assert len(reqs) == 1
    sched_cfg = reqs[0].run_config["ops"]["run_research_card_materialization_op"]["config"]
    assert sched_cfg["subject_key"] == "*"
    expected_universes = scheduled_universe_names("staging")
    assert sched_cfg["universe"] == ",".join(expected_universes)

    seen_universes: list[str] = []
    recorded.clear()
    monkeypatch.setattr(
        cards,
        "_resolve_head_for_cards",
        lambda _conn, *, universe, run_id: (f"capture-run:{universe}", datetime(2026, 9, 30, 0, 0, tzinfo=UTC)),
    )

    def _track_materialize(_conn: Any, *, universe: str, **_kw: Any) -> dict[str, int]:
        seen_universes.append(universe)
        return {"written": 2, "model_glm": 2, "failed": 0, "skipped_existing": 0}

    monkeypatch.setattr(cards, "materialize_head_research_cards", _track_materialize)
    monkeypatch.setattr(cards, "fallback_existing_count", lambda *_a, **_k: 0)
    totals = cards.run_research_card_materialization_op(ctx, cards.CardMaterializationConfig(**sched_cfg))
    assert seen_universes == list(expected_universes)
    assert totals == {
        "written": 2 * len(expected_universes),
        "model_glm": 2 * len(expected_universes),
        "failed": 0,
        "skipped_existing": 0,
    }
    assert recorded and recorded[0][1] is True


def test_strategy_summary_pagination_verify_card_html_and_build_card_prompt(monkeypatch: Any) -> None:
    """STRATEGY_SUMMARY paginates to poster capacity while preserving strategy_context and ticker in build_card_prompt (#2056)."""
    import json

    from truealpha_runtime.research_cards import StrategyContext, build_card_prompt, verify_card_html

    cutoff = datetime(2026, 9, 30, 0, 0, tzinfo=UTC)
    subjects = tuple(
        CardSubject(
            subject_id=f"issuer:{i}",
            display_name=f"T{i} · Company {i}",
            ticker=f"T{i}",
            rank=i + 1,
            availability=AvailabilityStatus.AVAILABLE,
            claim_class=ClaimClass.RESEARCH_HYPOTHESIS,
            metrics=(),
        )
        for i in range(10)
    )
    raw_summary = mod.ResearchCard(
        card_kind=CardKind.STRATEGY_SUMMARY,
        title="Large Model Value Strategy Summary",
        cutoff_at=cutoff,
        generated_from_report_id="report:summary",
        research_risk_note="Research output only.",
        source_attribution="TrueAlpha",
        subjects=subjects,
        strategy_context=StrategyContext(
            strategy_id="large_model_value_v0",
            definition_version="1.1.0",
            valuation_basis="price_to_gross_profit",
            selection_count=5,
            total_universe_count=10,
            selected_count=5,
            ranked_beyond_selection_count=2,
            rejected_above_band_count=1,
            excluded_count=2,
        ),
    )
    prompt = build_card_prompt(raw_summary)
    prompt_payload = json.loads(prompt.split("INPUT_RESEARCH_CARD_JSON:\n", 1)[1])
    assert prompt_payload["strategy_context"]["total_universe_count"] == 10
    assert prompt_payload["subjects"][0]["ticker"] == "T0"

    captured_cards: list[mod.ResearchCard] = []
    monkeypatch.setattr(mod, "MartResearchReadRepository", lambda **_k: object())
    monkeypatch.setattr(
        mod,
        "build_research_report",
        lambda _r, _repo, **_k: SimpleNamespace(report_id="report:summary", cutoff_at=cutoff, subjects=(), sections=()),
    )
    monkeypatch.setattr(mod, "build_card", lambda _rep, _kind: raw_summary)
    monkeypatch.setattr(mod, "build_strategy_context_from_report", lambda _r, **_k: raw_summary.strategy_context)
    monkeypatch.setattr(mod, "enrich_card_metadata", lambda card, _r, **_k: card)
    monkeypatch.setattr(
        mod,
        "_materialize_card_list",
        lambda _conn, items, **_k: (
            captured_cards.extend(c for _, _, c in items)
            or {"written": len(items), "model_glm": len(items), "failed": 0, "skipped_existing": 0}
        ),
    )

    out = mod.materialize_single_research_card(
        SimpleNamespace(),  # type: ignore[arg-type]
        run_id="capture-run:" + "e" * 64,
        cutoff=cutoff,
        card_kind=CardKind.STRATEGY_SUMMARY,
        subject_key="theme:large_model_value",
    )
    assert out["written"] == 1
    assert len(captured_cards) == 1
    bounded = captured_cards[0]
    assert len(bounded.subjects) == 4
    assert bounded.strategy_context is not None and bounded.strategy_context.selected_count == 5

    ok_html = (
        "<!DOCTYPE html><html><body style='width:1080px;height:1440px'>"
        f"<p>{cutoff.date().isoformat()}</p>"
        + "".join(f"<span>{s.display_name}</span>" for s in bounded.subjects)
        + "</body></html>"
    )
    ok, violations = verify_card_html(bounded, ok_html)
    assert ok is True, violations


def test_materialize_single_research_card_default_coverage_and_sensor_dispatch(monkeypatch: Any) -> None:
    import inspect
    import uuid

    import dagster as dg
    from data_engine.lanes import triggers
    from data_engine.lanes.cards import CARD_MATERIALIZATION_JOB_NAME

    sig = inspect.signature(mod.materialize_head_research_cards)
    assert sig.parameters["max_entities"].default == 25
    assert sig.parameters["include_strategy_summary"].default is True

    cutoff = datetime(2026, 9, 30, 0, 0, tzinfo=UTC)
    persisted: list[tuple[str, CardKind, str]] = []

    class _FakeReport:
        def __init__(self) -> None:
            self.report_id = "report:sc"
            self.cutoff_at = cutoff
            self.subjects = [SimpleNamespace(subject_id="NVDA")]
            self.sections = ()

    monkeypatch.setattr(mod, "MartResearchReadRepository", lambda **_k: object())
    monkeypatch.setattr(mod, "build_research_report", lambda _r, _repo, **_k: _FakeReport())
    monkeypatch.setattr(
        mod,
        "build_card",
        lambda report, kind: mod.ResearchCard(
            card_kind=kind,
            title="Supply Chain NVDA",
            cutoff_at=cutoff,
            generated_from_report_id=report.report_id,
            research_risk_note="Research output only.",
            source_attribution="fixture",
            subjects=(
                CardSubject(
                    subject_id="NVDA",
                    display_name="NVDA · NVIDIA",
                    ticker="NVDA",
                    availability=AvailabilityStatus.AVAILABLE,
                    claim_class=ClaimClass.RESEARCH_HYPOTHESIS,
                    causal_claim="scenario_only",
                    metrics=(),
                ),
            ),
        ),
    )
    monkeypatch.setattr(mod, "enrich_card_metadata", lambda card, _r, **_k: card)
    monkeypatch.setattr(
        mod,
        "generate_xhs_card_html",
        lambda *_a, **_k: SimpleNamespace(
            html="<html></html>",
            render_mode="model_glm",
            model="glm-4.5",
            invocation_id="inv:sc",
            prompt_sha256="c" * 64,
        ),
    )
    monkeypatch.setattr(
        mod,
        "persist_card_artifact",
        lambda _conn, **kw: persisted.append((kw["run_id"], kw["card"].card_kind, kw["subject_key"])),
    )

    class _FakeResult:
        def fetchone(self) -> None:
            return None

    class _FakeConn:
        def execute(self, _sql: str, _params: Any = None) -> _FakeResult:
            return _FakeResult()

    out = mod.materialize_single_research_card(
        _FakeConn(),
        run_id="capture-run:" + "d" * 64,
        cutoff=cutoff,
        card_kind=CardKind.SUPPLY_CHAIN,
        subject_key="NVDA",
    )
    assert out == {"written": 1, "model_glm": 1, "failed": 0, "skipped_existing": 0}
    assert persisted == [("capture-run:" + "d" * 64, CardKind.SUPPLY_CHAIN, "NVDA")]

    dedupe = str(uuid.uuid4())
    updates: list[Any] = []

    class _SensorRes:
        def __init__(self, rows: list[Any]) -> None:
            self._rows = rows

        def fetchall(self) -> list[Any]:
            return self._rows

    class _SensorConn:
        def execute(self, sql: str, params: Any = None) -> _SensorRes:
            if "from ops.pipeline_trigger_requests" in sql:
                return _SensorRes(
                    [
                        (
                            88,
                            cutoff,
                            dedupe,
                            CARD_MATERIALIZATION_JOB_NAME,
                            False,
                            {"card_kind": "company", "subject_key": "NVDA", "universe": "all"},
                        )
                    ]
                )
            if "update ops.pipeline_trigger_requests" in sql:
                updates.append(params)
            return _SensorRes([])

        def commit(self) -> None:
            return None

        def __enter__(self) -> _SensorConn:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

    monkeypatch.setattr(triggers, "consume_head_rollback_requests", lambda _c: [])
    monkeypatch.setattr(triggers.db, "connect", lambda: _SensorConn())
    reqs = list(triggers.pipeline_trigger_sensor(dg.build_sensor_context()))
    assert len(reqs) == 1
    assert reqs[0].job_name == CARD_MATERIALIZATION_JOB_NAME
    assert updates == [(f"manual:{dedupe}", 88)]


def test_real_verifier_allows_inline_svg_xmlns_and_blocks_xss_inside_materialize(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from data_engine.config import settings
    from truealpha_runtime.research_report import ResultValue

    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    cutoff = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    card = mod.ResearchCard(
        card_kind=CardKind.COMPANY,
        title="NVDA Card",
        cutoff_at=cutoff,
        generated_from_report_id="report:test:svg",
        research_risk_note="Research hypothesis.",
        source_attribution="TrueAlpha",
        subjects=(
            CardSubject(
                subject_id="NVDA",
                display_name="NVDA · NVIDIA",
                availability=AvailabilityStatus.AVAILABLE,
                claim_class=ClaimClass.RESEARCH_HYPOTHESIS,
                metrics=(
                    ResultValue(
                        label="p_gp",
                        value="33.341234",
                        cutoff_at=cutoff,
                        availability=AvailabilityStatus.AVAILABLE,
                    ),
                ),
            ),
        ),
    )
    svg_html = (
        "<!DOCTYPE html><html><body style='width:1080px;height:1440px'>"
        "<h1>NVDA · NVIDIA 深度估值</h1><p>截至 2026-12-01，当前 P/GP 约 33.3x。</p>"
        "<svg xmlns='http://www.w3.org/2000/svg' width='400' height='120'>"
        "<rect x='0' y='0' width='200' height='24' fill='#00C2B8'/></svg>"
        "</body></html>"
    )
    persisted: list[str] = []

    class _NoopConn:
        autocommit = False

        def execute(self, *_a: Any, **_kw: Any) -> Any:
            return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])

    monkeypatch.setattr(
        mod,
        "persist_card_artifact",
        lambda _conn, **kw: persisted.append(str(kw["html"])),
    )
    res = mod._materialize_card_list(
        _NoopConn(),  # type: ignore[arg-type]
        [("run:1", "NVDA", card)],
        convention="historical_cagr",
        universe="all",
        now=cutoff,
        transport=lambda _u, _h, _b: (
            200,
            json.dumps(
                {
                    "model": "glm-5",
                    "choices": [{"finish_reason": "stop", "message": {"content": svg_html}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
                }
            ).encode("utf-8"),
        ),
    )
    assert res == {"written": 1, "model_glm": 1, "failed": 0, "skipped_existing": 0}
    assert len(persisted) == 1
    assert "http://www.w3.org/2000/svg" in persisted[0]


def test_materialize_card_list_isolates_sql_error_with_savepoint_and_commits_per_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQL error during card #1 rolls back only its SAVEPOINT and never triggers InFailedSqlTransaction on card #2 (#2056)."""
    cutoff = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)

    def _card(sid: str) -> mod.ResearchCard:
        return mod.ResearchCard(
            card_kind=CardKind.COMPANY,
            title=f"{sid} Card",
            cutoff_at=cutoff,
            generated_from_report_id=f"report:{sid}",
            research_risk_note="Research hypothesis.",
            source_attribution="TrueAlpha",
            subjects=(
                CardSubject(
                    subject_id=sid,
                    display_name=sid,
                    availability=AvailabilityStatus.AVAILABLE,
                    claim_class=ClaimClass.RESEARCH_HYPOTHESIS,
                    metrics=(),
                ),
            ),
        )

    class _TxCtx:
        def __init__(self, conn: _SavepointConn) -> None:
            self._conn = conn
            self._saved_failed = False

        def __enter__(self) -> _TxCtx:
            self._conn.savepoints_entered += 1
            self._saved_failed = self._conn.in_failed_tx
            return self

        def __exit__(self, exc_type: Any, _exc: Any, _tb: Any) -> None:
            if exc_type is not None:
                self._conn.in_failed_tx = self._saved_failed
                self._conn.savepoint_rollbacks += 1

    class _SavepointConn:
        autocommit = False

        def __init__(self) -> None:
            self.in_failed_tx = False
            self.savepoints_entered = 0
            self.savepoint_rollbacks = 0
            self.rollbacks = 0
            self.commits = 0
            self.persisted: list[str] = []

        def transaction(self) -> _TxCtx:
            return _TxCtx(self)

        def rollback(self) -> None:
            self.in_failed_tx = False
            self.rollbacks += 1

        def commit(self) -> None:
            if self.in_failed_tx:
                raise RuntimeError("InFailedSqlTransaction on commit")
            self.commits += 1

        def execute(self, sql: str, params: Any = None) -> Any:
            if self.in_failed_tx:
                raise RuntimeError("InFailedSqlTransaction: current transaction is aborted")
            if "insert into mart.research_card_artifacts" in sql:
                subject_key = str(params[3])
                if subject_key == "FAIL_PERSIST":
                    self.in_failed_tx = True
                    raise RuntimeError("simulated SQL insert error")
                self.persisted.append(subject_key)
            return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])

    def _fake_generate(conn: _SavepointConn, *, card: mod.ResearchCard, **_kw: Any) -> Any:
        sid = card.subjects[0].subject_id
        if sid == "FAIL_GEN":
            conn.in_failed_tx = True
            raise RuntimeError("simulated SQL error in llm.invoke")
        return SimpleNamespace(
            html="<html><body>card</body></html>",
            render_mode="model_glm",
            model="glm-5.3-flash",
            invocation_id=f"inv:{sid}",
            prompt_sha256="c" * 64,
        )

    monkeypatch.setattr(mod, "generate_xhs_card_html", _fake_generate)

    conn = _SavepointConn()
    res = mod._materialize_card_list(
        conn,  # type: ignore[arg-type]
        [
            ("run:1", "FAIL_GEN", _card("FAIL_GEN")),
            ("run:1", "FAIL_PERSIST", _card("FAIL_PERSIST")),
            ("run:1", "NVDA", _card("NVDA")),
        ],
        convention="historical_cagr",
        universe="topt",
        now=cutoff,
    )
    assert res == {"written": 1, "model_glm": 1, "failed": 2, "skipped_existing": 0}
    assert conn.savepoints_entered == 2
    assert conn.savepoint_rollbacks == 1
    assert conn.rollbacks == 1
    assert conn.commits == 3
    assert conn.persisted == ["NVDA"]
    assert conn.in_failed_tx is False

    # Also verify guarded rollback fallback when connection has no .transaction() method.
    class _NoTxConn:
        autocommit = False

        def __init__(self) -> None:
            self.in_failed_tx = False
            self.rollbacks = 0
            self.commits = 0
            self.persisted: list[str] = []

        def commit(self) -> None:
            self.commits += 1

        def rollback(self) -> None:
            self.in_failed_tx = False
            self.rollbacks += 1

        def execute(self, sql: str, params: Any = None) -> Any:
            if self.in_failed_tx:
                raise RuntimeError("InFailedSqlTransaction: current transaction is aborted")
            if "insert into mart.research_card_artifacts" in sql:
                subject_key = str(params[3])
                if subject_key == "FAIL_PERSIST":
                    self.in_failed_tx = True
                    raise RuntimeError("simulated SQL error")
                self.persisted.append(subject_key)
            return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])

    no_tx_conn = _NoTxConn()
    res_no_tx = mod._materialize_card_list(
        no_tx_conn,  # type: ignore[arg-type]
        [
            ("run:1", "FAIL_PERSIST", _card("FAIL_PERSIST")),
            ("run:1", "MSFT", _card("MSFT")),
        ],
        convention="historical_cagr",
        universe="topt",
        now=cutoff,
    )
    assert res_no_tx == {"written": 1, "model_glm": 1, "failed": 1, "skipped_existing": 0}
    assert no_tx_conn.rollbacks == 1
    assert no_tx_conn.commits == 3
    assert no_tx_conn.persisted == ["MSFT"]


def test_card_validation_and_persist_rollbacks_preserve_model_invocations_and_avoid_open_tx_during_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from data_engine.config import settings

    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    cutoff = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)

    def _card(sid: str) -> mod.ResearchCard:
        return mod.ResearchCard(
            card_kind=CardKind.COMPANY,
            title=f"{sid} Card",
            cutoff_at=cutoff,
            generated_from_report_id=f"report:{sid}",
            research_risk_note="Research hypothesis.",
            source_attribution="TrueAlpha",
            subjects=(
                CardSubject(
                    subject_id=sid,
                    display_name=f"{sid} Corp",
                    availability=AvailabilityStatus.AVAILABLE,
                    claim_class=ClaimClass.RESEARCH_HYPOTHESIS,
                    metrics=(),
                ),
            ),
        )

    class _Tx:
        def __init__(self, conn: _TrackingConn) -> None:
            self._conn = conn
            self._saved: list[str] = []

        def __enter__(self) -> _Tx:
            self._conn.tx_depth += 1
            self._saved = list(self._conn.uncommitted_invocations)
            return self

        def __exit__(self, exc_type: Any, _exc: Any, _tb: Any) -> None:
            self._conn.tx_depth -= 1
            if exc_type is not None:
                self._conn.uncommitted_invocations = self._saved
                self._conn.in_failed_tx = False

    class _TrackingConn:
        autocommit = False

        def __init__(self) -> None:
            self.in_tx = False
            self.tx_depth = 0
            self.in_failed_tx = False
            self.uncommitted_invocations: list[str] = []
            self.committed_invocations: list[str] = []

        def transaction(self) -> _Tx:
            return _Tx(self)

        def rollback(self) -> None:
            self.in_tx = False
            self.in_failed_tx = False
            self.uncommitted_invocations.clear()

        def commit(self) -> None:
            self.in_tx = False
            self.committed_invocations.extend(self.uncommitted_invocations)
            self.uncommitted_invocations.clear()

        def execute(self, sql: str, params: Any = None) -> Any:
            self.in_tx = True
            low = " ".join(sql.lower().split())
            if "insert into staging.model_invocations" in low:
                self.uncommitted_invocations.append(str(params[6]))
            elif "insert into mart.research_card_artifacts" in low:
                self.in_failed_tx = True
                raise RuntimeError("card persist failed")
            return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])

    conn = _TrackingConn()
    tx_state_during_http: list[bool] = []

    def _transport(_u: str, _h: dict[str, str], body: bytes) -> tuple[int, bytes]:
        tx_state_during_http.append(conn.in_tx)
        decoded = body.decode("utf-8")
        if "BAD_HTML" in decoded:
            html = "<html><body>missing facts</body></html>"
        else:
            html = (
                "<!DOCTYPE html><html><body style='width:1080px;height:1440px'>"
                "<p>PERSIST_FAIL Corp · 2026-12-01</p></body></html>"
            )
        return 200, json.dumps(
            {
                "model": "glm-5",
                "choices": [{"finish_reason": "stop", "message": {"content": html}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            }
        ).encode("utf-8")

    bad_card = _card("BAD_HTML")
    persist_card = _card("PERSIST_FAIL")
    res = mod._materialize_card_list(
        conn,  # type: ignore[arg-type]
        [("run:1", "BAD_HTML", bad_card), ("run:1", "PERSIST_FAIL", persist_card)],
        convention="historical_cagr",
        universe="topt",
        now=cutoff,
        transport=_transport,
    )
    assert res == {"written": 0, "model_glm": 0, "failed": 2, "skipped_existing": 0}
    assert tx_state_during_http == [False, False]
    assert conn.committed_invocations == [bad_card.card_id, persist_card.card_id]


def test_materialize_head_research_cards_isolates_per_report_build_failures(monkeypatch: Any) -> None:
    cutoff = datetime(2026, 9, 30, 0, 0, tzinfo=UTC)
    persisted: list[str] = []

    class _FakeReport:
        def __init__(self, kind: str, subject_ids: list[str]) -> None:
            self.report_id = f"report:{kind}"
            self.cutoff_at = cutoff
            self.subjects = [SimpleNamespace(subject_id=sid) for sid in subject_ids]
            self.sections = ()

    def _fake_build_report(req: Any, _repo: Any, *, context: Any = None) -> _FakeReport:
        if req.target_entity_ids == ("issuer:bad",):
            raise RuntimeError("broken company report")
        if req.target_entity_ids == ("etf:bad",):
            raise ValueError("broken etf report")
        if req.target_entity_ids == ("theme:large_model_value",):
            return _FakeReport("ranking", ["issuer:bad", "issuer:good"])
        return _FakeReport("ok", list(req.target_entity_ids))

    def _fake_build_card(report: _FakeReport, card_kind: CardKind) -> mod.ResearchCard:
        return mod.ResearchCard(
            card_kind=card_kind,
            title=f"Title {card_kind.value}",
            cutoff_at=cutoff,
            generated_from_report_id=report.report_id,
            research_risk_note="Research output only.",
            source_attribution="fixture",
            subjects=tuple(
                CardSubject(
                    subject_id=s.subject_id,
                    display_name=s.subject_id,
                    ticker=s.subject_id.upper(),
                    availability=AvailabilityStatus.AVAILABLE,
                    claim_class=ClaimClass.RESEARCH_HYPOTHESIS,
                    metrics=(),
                )
                for s in report.subjects
            ),
        )

    class _FakeConn:
        def execute(self, sql: str, _params: Any = None) -> Any:
            if "from mart.fund_virtual_company" in sql:
                return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [("etf:bad",), ("etf:good",)])
            return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])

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
            model="glm-5.3-flash",
            invocation_id="inv:3",
            prompt_sha256="c" * 64,
        ),
    )
    monkeypatch.setattr(mod, "persist_card_artifact", lambda _conn, **kw: persisted.append(kw["subject_key"]))

    counts = mod.materialize_head_research_cards(
        _FakeConn(),  # type: ignore[arg-type]
        run_id="capture-run:" + "d" * 64,
        cutoff=cutoff,
        universe="topt",
        max_entities=5,
    )
    assert counts == {"written": 4, "model_glm": 4, "failed": 2, "skipped_existing": 0}
    assert persisted == ["theme:large_model_value", "theme:large_model_value", "issuer:good", "etf:good"]


@pytest.fixture
def card_database() -> Iterator[str]:
    """A migrated database that holds no head of any other test: the newest head decides here."""
    with isolated_test_database("research_cards", template=None) as url:
        yield str(url)


def _seed_consumer_head(connection: Any, universe: str, minutes_ago: int) -> str:
    """One consumer head in the real `mart.served_head`."""
    at = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    digest = hashlib.sha256(f"cards|{universe}|{at.isoformat()}".encode()).hexdigest()
    run_id = f"capture-run:{digest}"
    connection.execute(
        "insert into staging.evidence_nodes "
        "(node_id, kind, content_sha256, valid_from, transaction_time, recorded_at) "
        "values (%s, 'capture_run', %s, %s, %s, %s)",
        (run_id, digest, at.date(), at, at),
    )
    connection.execute(
        "insert into mart.current_pointer (pointer_id, content_sha256, environment, universe_id, "
        "universe_version, factor_id, target_run_id, sequence, previous_run_id, advanced_at) "
        "select %s, %s, environment, %s, 'v1', 'gross_profit_per_employee', %s, 0, null, %s "
        "from mart.environment_identity",
        (f"current-pointer:{digest}", digest, f"universe:{universe}-us-cards-{digest[:12]}", run_id, at),
    )
    return run_id


def test_each_lane_resolves_the_consumer_head_of_its_own_universe(card_database: str) -> None:
    from data_engine.lanes import cards
    from truealpha_contracts.environment_contract import UnknownUniverse

    connection = psycopg.connect(card_database)
    topt = _seed_consumer_head(connection, "topt", minutes_ago=3)
    qqq = _seed_consumer_head(connection, "qqq", minutes_ago=2)
    sp500 = _seed_consumer_head(connection, "sp500", minutes_ago=1)

    def resolved(universe: str) -> str:
        head = cards._resolve_head_for_cards(connection, universe=universe, run_id=None)
        assert head is not None, universe
        return head[0]

    assert resolved("topt") == topt
    assert resolved("universe-list:qqq") == qqq, "the lane name, not the newest head of any universe"
    assert resolved("qqq") == qqq, "a manual trigger names the universe key"
    assert resolved("universe-list:sp500") == sp500
    assert resolved("all") == resolved("") == sp500
    for run_id in (None, sp500):
        with pytest.raises(UnknownUniverse):
            cards._resolve_head_for_cards(connection, universe="universe-list:nasdaq", run_id=run_id)
    connection.close()


def test_head_sensor_requests_cards_once_per_new_head(card_database: str, monkeypatch: Any) -> None:
    import dagster as dg
    from data_engine.lanes import cards

    connection = psycopg.connect(card_database)
    monkeypatch.setattr(cards.db, "connect", lambda: nullcontext(connection))
    sensor = cards._build_research_cards_head_sensor("staging")
    assert sensor.default_status == dg.DefaultSensorStatus.RUNNING
    assert cards._build_research_cards_head_sensor("preview").default_status == dg.DefaultSensorStatus.STOPPED
    assert sensor.name in {s.name for s in cards.build_definitions("staging").sensors or ()}

    heads = {
        "topt": _seed_consumer_head(connection, "topt", minutes_ago=6),
        "universe-list:qqq": _seed_consumer_head(connection, "qqq", minutes_ago=5),
        "universe-list:sp500": _seed_consumer_head(connection, "sp500", minutes_ago=4),
    }

    def evaluate(cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
        data = sensor.evaluate_tick(dg.build_sensor_context(cursor=cursor))
        configs = [r.run_config["ops"]["run_research_card_materialization_op"]["config"] for r in data.run_requests]
        return configs, data.cursor

    configs, cursor = evaluate(None)
    assert {c["universe"]: c["run_id"] for c in configs} == heads
    assert {c["subject_key"] for c in configs} == {"*"}

    configs, cursor = evaluate(cursor)
    assert configs == [], "an unchanged head is requested once"

    advanced = _seed_consumer_head(connection, "qqq", minutes_ago=1)
    configs, cursor = evaluate(cursor)
    assert [(c["universe"], c["run_id"]) for c in configs] == [("universe-list:qqq", advanced)]
    assert evaluate(cursor)[0] == []
    connection.close()


def test_a_run_of_one_universe_records_only_a_failing_research_cards_verdict(monkeypatch: Any) -> None:
    import dagster as dg
    from data_engine.lanes import cards
    from data_engine.quality import nightly_verdicts

    recorded: list[bool | None] = []
    monkeypatch.setattr(nightly_verdicts, "is_registered", lambda *_a, **_k: True)
    monkeypatch.setattr(nightly_verdicts, "record", lambda _name, *, ok, **_k: recorded.append(ok))
    monkeypatch.setattr(cards, "scheduled_universe_names", lambda *_a: ("topt", "universe-list:qqq"))
    monkeypatch.setattr(cards.db, "connect", lambda: nullcontext(SimpleNamespace(commit=lambda: None)))
    head = ("capture-run:" + "a" * 64, datetime(2026, 9, 30, tzinfo=UTC))
    monkeypatch.setattr(cards, "_resolve_head_for_cards", lambda *_a, **_k: head)
    monkeypatch.setattr(cards, "fallback_existing_count", lambda *_a, **_k: 0)

    def run(universe: str, *, failed: int = 0, capacity_limited: int = 0, run_id: str | None = None) -> None:
        recorded.clear()
        counts = {"written": 0 if capacity_limited else 9, "failed": failed, "capacity_limited": capacity_limited}
        monkeypatch.setattr(cards, "materialize_head_research_cards", lambda *_a, **_k: counts)
        config = cards.CardMaterializationConfig(
            executed_at="2026-11-30T04:30:00+00:00", subject_key="*", universe=universe, run_id=run_id
        )
        cards.run_research_card_materialization_op(dg.build_op_context(), config)

    for partial in ("universe-list:qqq", "all"):
        run(partial)
        assert recorded == [], f"{partial}: a pass would hide the failure of a universe it did not read"
        run(partial, capacity_limited=3)
        assert recorded == [], f"{partial}: so would a pending verdict"
        run(partial, failed=9)
        assert recorded == [False]

    run("topt,universe-list:qqq", run_id=head[0])
    assert recorded == [], "one pinned run_id is one universe's cards"
    run("topt,universe-list:qqq")
    assert recorded == [True]


def _seed_captured_head(connection: Any, universe: str, *, cutoff: datetime, with_strategy_run: bool = True) -> str:
    """A capture run, the strategy run bound to it with one selected issuer, and its consumer head.

    Returns the issuer id of that decision.
    """

    def _addressed(kind: str, identity: dict[str, Any]) -> tuple[str, str]:
        payload = json.dumps(identity)
        row = connection.execute(
            "select %s || ':' || raw.canonical_sha256(jsonb_build_object('kind', %s::text, 'identity', %s::jsonb)), "
            "raw.canonical_sha256(%s::jsonb)",
            (kind, kind, payload, payload),
        ).fetchone()
        return str(row[0]), str(row[1])

    universe_id = f"universe:{universe}-us-2026-03-31"
    digest = hashlib.sha256(f"cards|{universe}".encode()).hexdigest()
    environment = connection.execute("select environment from mart.environment_identity").fetchone()[0]
    refs = [{"content_sha256": digest, "universe_id": universe_id, "universe_version": "2026-03-31"}]
    cutoff_iso = cutoff.isoformat().replace("+00:00", "Z")
    campaign = {
        "campaign_policy_id": "test.cards:v1",
        "environment": environment,
        "cutoff": cutoff_iso,
        "universe_refs": refs,
    }
    campaign_id, campaign_sha = _addressed("capture-campaign", campaign)
    connection.execute(
        "insert into raw.capture_campaigns (campaign_id, content_sha256, policy_id, environment, cutoff, "
        "cutoff_canonical, universe_refs) values (%s, %s, 'test.cards:v1', %s, %s, %s, %s::jsonb)",
        (campaign_id, campaign_sha, environment, cutoff, cutoff_iso, json.dumps(refs)),
    )
    schedule_policy_id, scope_id = f"schedule-policy:{digest}", f"capture-scope:{digest}"
    connection.execute(
        "insert into raw.capture_schedule_policies (schedule_policy_id, content_sha256, policy_version, "
        "demanded_cadence, provider_availability_cadence, freshness_max_age, retry_policy, payload) values "
        "(%s, %s, 'test-cards:v1', interval '1 day', 'manual-only:v1', interval '30 days', '{}'::jsonb, '{}'::jsonb)",
        (schedule_policy_id, digest),
    )
    run = {
        "campaign_id": campaign_id,
        "run_sequence": 1,
        "schedule_policy_id": schedule_policy_id,
        "capture_scope_id": scope_id,
    }
    run_id, run_sha = _addressed("capture-run", run)
    connection.execute(
        "insert into raw.capture_runs (run_id, campaign_id, run_sequence, schedule_policy_id, capture_scope_id, "
        "content_sha256) values (%s, %s, 1, %s, %s, %s)",
        (run_id, campaign_id, schedule_policy_id, scope_id, run_sha),
    )
    connection.execute(
        "insert into staging.evidence_nodes (node_id, kind, content_sha256, valid_from, transaction_time, "
        "recorded_at) values (%s, 'capture_run', %s, %s, %s, %s)",
        (run_id, run_id.split(":", 1)[1], cutoff.date(), cutoff, cutoff),
    )
    issuer_id = str(uuid.uuid5(uuid.NAMESPACE_URL, digest))
    if with_strategy_run:
        connection.execute(
            "insert into mart.strategy_runs (strategy_run_id, content_sha256, strategy_key, strategy_version, "
            "definition_content_sha256, corpus_sha256, claim_ceiling, executed_at) "
            "values (%s, %s, 'large_model_value_v0', '1.0.0', %s, %s, 'preview', %s)",
            (f"strategy-run:{digest}", digest, "a" * 64, "b" * 64, cutoff),
        )
        connection.execute(
            "insert into mart.strategy_run_capture_bindings (capture_run_id, strategy_run_id, bound_by) "
            "values (%s, %s, 'tick')",
            (run_id, f"strategy-run:{digest}"),
        )
        connection.execute(
            "insert into mart.strategy_decisions (strategy_decision_id, content_sha256, strategy_run_id, issuer_id, "
            "cutoff_at, capital_adjusted_labor_efficiency, tier, current_price_to_sales, target_price_to_sales, "
            "valuation_gap, eligible, outcome, rank, target_weight) "
            "values (%s, %s, %s, %s, %s, '1234', 'tech', '2', '4', '0.5', true, 'selected', 1, '1.0')",
            (f"strategy-decision:{digest}", digest, f"strategy-run:{digest}", issuer_id, cutoff),
        )
    connection.execute(
        "insert into mart.current_pointer (pointer_id, content_sha256, environment, universe_id, universe_version, "
        "factor_id, target_run_id, sequence, previous_run_id, advanced_at) "
        "values (%s, %s, %s, %s, 'cards-test', 'gross_profit_per_employee', %s, 0, null, %s)",
        (f"current-pointer:{digest}", digest, environment, universe_id, run_id, cutoff),
    )
    return issuer_id


def test_cards_of_a_head_that_is_not_the_newest_hold_the_issuers_of_its_own_strategy_run(
    card_database: str, monkeypatch: Any
) -> None:
    """Another universe ticked later: the cards of this head must not read that universe's run."""
    import dagster as dg
    from data_engine.lanes import cards

    monkeypatch.setattr(
        mod,
        "generate_xhs_card_html",
        lambda *_a, **_k: SimpleNamespace(
            html="<html></html>", render_mode="model_glm", model="m", invocation_id=None, prompt_sha256="b" * 64
        ),
    )
    now = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(mod.settings, "database_url", card_database)
    with psycopg.connect(card_database) as connection:
        topt = _seed_captured_head(connection, "topt", cutoff=now - timedelta(hours=3))
        _seed_captured_head(connection, "sp500", cutoff=now - timedelta(hours=1))
        _seed_captured_head(connection, "qqq", cutoff=now - timedelta(hours=2), with_strategy_run=False)

    def build(universe: str) -> tuple[dict[str, int], list[tuple[str, str, dict[str, Any]]]]:
        config = cards.CardMaterializationConfig(executed_at=now.isoformat(), subject_key="*", universe=universe)
        counts = cards.run_research_card_materialization_op(dg.build_op_context(), config)
        with psycopg.connect(card_database) as connection:
            rows = connection.execute(
                "select card_kind, subject_key, card_json from mart.research_card_artifacts "
                "where universe = %s order by card_kind",
                (universe,),
            ).fetchall()
        return counts, rows

    counts, rows = build("topt")
    assert counts == {"written": 3, "model_glm": 3, "failed": 0, "skipped_existing": 0}
    assert [(kind, subject) for kind, subject, _ in rows] == [
        ("company", topt),
        ("ranking", "theme:large_model_value"),
        ("strategy_summary", "theme:large_model_value"),
    ]
    for kind, _, card in rows:
        assert [s["subject_id"] for s in card["subjects"]] == [topt], kind
        assert card["subjects"][0]["metrics"], kind
    assert "1234" in {m["value"] for m in rows[0][2]["subjects"][0]["metrics"]}

    # A head with no strategy run gets no placeholder card: the row could never be replaced.
    counts, rows = build("universe-list:qqq")
    assert (counts["written"], counts["failed"], rows) == (0, 1, [])
