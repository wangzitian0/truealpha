"""Falsifiable Wave 4 tests for XHS cards, universe normalization, geometric CAGR Entity 360, and backtest trigger."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from llm_service.api.v1 import _deps
from llm_service.main import app
from llm_service.services import auth_service, entities_service, library_service, strategy_service
from truealpha_contracts.execution import AvailabilityStatus
from truealpha_runtime.research_cards import (
    CardKind,
    CardSubject,
    ClaimClass,
    ResearchCard,
    verify_card_html,
)
from truealpha_runtime.research_report import (
    ReportSection,
    ReportSectionKind,
    ReportSubject,
    ResearchReportKind,
    ResearchReportRequest,
    ResultValue,
)

pytestmark = [pytest.mark.contract, pytest.mark.deps]


def test_normalize_ranking_universe_accepts_universe_list_and_prefix_ids() -> None:
    assert strategy_service.normalize_ranking_universe("universe-list:qqq") == "qqq"
    assert strategy_service.normalize_ranking_universe("universe-list:topt") == "topt"
    assert strategy_service.normalize_ranking_universe("universe:qqq-us-2026") == "qqq"
    assert strategy_service.normalize_ranking_universe("all") == "all"
    assert strategy_service.normalize_ranking_universe("nonexistent") is None


def test_export_or_render_card_routes_etf_and_supply_chain_cards(monkeypatch: pytest.MonkeyPatch) -> None:
    cutoff = datetime(2026, 6, 30, 23, 59, 59, tzinfo=UTC)
    seen_requests: list[ResearchReportRequest] = []

    class _FakeRepo:
        provenance_label = "test"
        _database_url = None

        def load_subjects(self, *, request: ResearchReportRequest, context: Any) -> tuple[ReportSubject, ...]:
            del context
            seen_requests.append(request)
            if request.report_kind is ResearchReportKind.ETF:
                return (
                    ReportSubject(
                        subject_id="etf:qqq",
                        display_name="Invesco QQQ Trust",
                        sections=(
                            ReportSection(
                                section_kind=ReportSectionKind.ETF_VIRTUAL_COMPANY,
                                title="ETF virtual company",
                                availability=AvailabilityStatus.AVAILABLE,
                                results=(
                                    ResultValue(
                                        label="weighted_valuation_gap",
                                        value="0.14",
                                        cutoff_at=cutoff,
                                        availability=AvailabilityStatus.AVAILABLE,
                                    ),
                                    ResultValue(
                                        label="virtual_revenue",
                                        value="1000000",
                                        cutoff_at=cutoff,
                                        availability=AvailabilityStatus.AVAILABLE,
                                    ),
                                ),
                            ),
                        ),
                    ),
                )
            return (
                ReportSubject(
                    subject_id="NVDA",
                    display_name="NVDA · NVIDIA",
                    sections=(
                        ReportSection(
                            section_kind=ReportSectionKind.SUPPLY_CHAIN,
                            title="Supply-chain exposure",
                            availability=AvailabilityStatus.AVAILABLE,
                            results=(
                                ResultValue(
                                    label="exposure_score",
                                    value="0.25",
                                    cutoff_at=cutoff,
                                    availability=AvailabilityStatus.AVAILABLE,
                                ),
                            ),
                        ),
                    ),
                ),
            )

    etf_html = "<!DOCTYPE html><html><body>Invesco QQQ Trust 0.14 1000000 Research output only.</body></html>"
    sc_html = "<!DOCTYPE html><html><body>NVDA scenario_only 0.25 Research output only.</body></html>"
    monkeypatch.setattr(
        library_service,
        "_lookup_governed_card_artifact",
        lambda **k: (etf_html if k.get("card_kind") == "etf" else sc_html, "model_glm"),
    )
    monkeypatch.setattr(library_service, "verify_card_html", lambda *_a, **_k: (True, ()))
    principal = auth_service.PrincipalRecord(principal_id="p:1", tenant_id="t:1", principal_kind="member")
    ctx = auth_service.access_context_for(principal)

    etf_card = library_service.export_or_render_card(
        ctx,
        library_service.CardExportRequest(
            card_kind=CardKind.ETF,
            issuer_id="etf:qqq",
            cutoff=cutoff.isoformat(),
            persist=False,
        ),
        research_repo=_FakeRepo(),
        database_url="postgresql://test",
    )
    assert etf_card.card_kind == "etf"
    assert etf_card.rendered_html and "Invesco QQQ Trust" in etf_card.rendered_html
    assert seen_requests[-1].report_kind is ResearchReportKind.ETF

    sc_card = library_service.export_or_render_card(
        ctx,
        library_service.CardExportRequest(
            card_kind=CardKind.SUPPLY_CHAIN,
            issuer_id="NVDA",
            cutoff=cutoff.isoformat(),
            persist=False,
        ),
        research_repo=_FakeRepo(),
        database_url="postgresql://test",
    )
    assert sc_card.card_kind == "supply_chain"
    assert sc_card.rendered_html and "scenario_only" in sc_card.rendered_html
    assert seen_requests[-1].report_kind is ResearchReportKind.COMPANY

    monkeypatch.setattr(library_service, "_lookup_governed_card_artifact", lambda **_k: None)
    with pytest.raises(LookupError):
        library_service.export_or_render_card(
            ctx,
            library_service.CardExportRequest(
                card_kind=CardKind.ETF,
                issuer_id="etf:qqq",
                cutoff=cutoff.isoformat(),
                persist=False,
            ),
            research_repo=_FakeRepo(),
        )
    with pytest.raises(ValueError, match="Paginated HTML card export is not supported"):
        library_service.export_or_render_card(
            ctx,
            library_service.CardExportRequest(
                card_kind=CardKind.ETF,
                issuer_id="etf:qqq",
                cutoff=cutoff.isoformat(),
                page=1,
                format="html",
                persist=False,
            ),
            research_repo=_FakeRepo(),
        )


def test_entity_detail_reads_materialized_geometric_cagr_peg_node() -> None:
    decision = strategy_service.StrategyDecisionItemDto(
        issuer_id="issuer:cik:0001",
        label="TEST",
        cutoff_at="2026-04-01T00:00:00Z",
        outcome="eligible",
        eligible=True,
        peg=None,
        peg_reason_codes=["loss_year_in_growth_window"],
    )
    nodes = [
        entities_service.TraceNodeValueDto(node_key="peg_geometric_cagr", value="0.6842", confidence="0.80"),
        entities_service.TraceNodeValueDto(node_key="peg_geometric_cagr_rank", value="3", confidence="0.80"),
    ]
    out = entities_service._apply_entity_peg_convention([decision], nodes, "geometric_cagr")
    assert out[0].peg == "0.6842"
    assert out[0].peg_rank == 3
    assert out[0].peg_reason_codes == []

    # Guidance present uses peg_guidance; guidance absent fails closed cleanly.
    g_nodes = [
        entities_service.TraceNodeValueDto(node_key="peg_guidance", value="0.9120", confidence="0.72"),
        entities_service.TraceNodeValueDto(node_key="peg_guidance_rank", value="2", confidence="0.72"),
    ]
    g_out = entities_service._apply_entity_peg_convention([decision], g_nodes, "guidance")
    assert g_out[0].peg == "0.9120"
    assert g_out[0].peg_rank == 2
    assert g_out[0].peg_reason_codes == []
    g_miss = entities_service._apply_entity_peg_convention([decision], [], "guidance")
    assert g_miss[0].peg is None
    assert g_miss[0].peg_reason_codes == ["growth_convention_unsourced:company_guidance"]


def test_backtest_trigger_endpoint_requires_admin_and_inserts_into_pipeline_trigger_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: list[tuple[str, Any]] = []

    class _FakeCur:
        def execute(self, sql: str, params: Any = None) -> None:
            recorded.append((sql, params))

        def fetchone(self) -> dict[str, int]:
            return {"request_id": 77}

    monkeypatch.setattr(strategy_service, "with_app_runtime", lambda fn, **_k: fn(_FakeCur()))
    member = auth_service.PrincipalRecord(principal_id="p:mem", tenant_id="t:1", principal_kind="member")
    admin = auth_service.PrincipalRecord(principal_id="p:adm", tenant_id="t:1", principal_kind="administrator")
    app.dependency_overrides[_deps.require_principal] = lambda: member
    try:
        denied = TestClient(app).post(
            "/api/v1/strategy/backtests/trigger",
            json={"definition_resource": "large_model_value_v0_definition_1_1_0.json"},
        )
    finally:
        app.dependency_overrides.clear()
    assert denied.status_code == 403

    app.dependency_overrides[_deps.require_principal] = lambda: admin
    app.dependency_overrides[_deps.require_admin] = lambda: admin
    try:
        resp = TestClient(app).post(
            "/api/v1/strategy/backtests/trigger",
            json={
                "definition_resource": "large_model_value_v0_definition_1_1_0.json",
                "idempotency_key": "bt-key-1",
                "release_manifest_id": "release-manifest:test-1",
            },
        )
        from truealpha_contracts.strategy import load_live_strategy_definition

        custom_def_dict = load_live_strategy_definition().model_dump(mode="json")
        custom_resp = TestClient(app).post(
            "/api/v1/strategy/backtests/trigger",
            json={
                "custom_definition": custom_def_dict,
                "idempotency_key": "bt-custom-1",
            },
        )
        bad_range = TestClient(app).post(
            "/api/v1/strategy/backtests/trigger",
            json={"start_cutoff": "2026-06-01T00:00:00Z", "end_cutoff": "2025-01-01T00:00:00Z"},
        )
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 202
    assert custom_resp.status_code == 202
    assert bad_range.status_code == 400
    body = resp.json()
    assert body["request_id"] == 77
    assert body["dedupe_key"] == "bt-key-1"
    assert body["job_name"] == "nightly_backtest_pipeline"
    assert body["run_key"] == f"manual:{body['dedupe_key']}"
    assert body["release_manifest_id"] == "release-manifest:test-1"
    assert body["exploratory"] is False
    custom_body = custom_resp.json()
    assert custom_body["custom_definition_sha256"] and len(custom_body["custom_definition_sha256"]) == 64
    assert custom_body["exploratory"] is True
    assert any("ops.pipeline_trigger_requests" in sql for sql, _ in recorded)

    import asyncio
    import json

    from llm_service.mcp import build_mcp_server
    from llm_service.mcp_auth import bind_mcp_principal_kind
    from truealpha_runtime.access import PrincipalKind

    mcp = build_mcp_server()
    with bind_mcp_principal_kind(PrincipalKind.ADMINISTRATOR):
        raw_res = asyncio.run(
            mcp.call_tool(
                "strategy_backtest_trigger",
                {
                    "request": {
                        "custom_definition": custom_def_dict,
                        "release_manifest_id": "release-manifest:mcp-1",
                        "idempotency_key": "bt-mcp-1",
                    }
                },
            )
        )
    content = raw_res[0] if isinstance(raw_res, tuple) else raw_res
    mcp_body = json.loads(content[0].text)
    assert mcp_body["dedupe_key"] == "bt-mcp-1"
    assert mcp_body["release_manifest_id"] == "release-manifest:mcp-1"
    assert mcp_body["custom_definition_sha256"] == custom_body["custom_definition_sha256"]
    assert mcp_body["exploratory"] is True


def test_verify_card_html_allows_inline_svg_and_rounded_numbers_while_blocking_xss_and_missing_subject() -> None:
    cutoff = datetime(2026, 6, 30, 23, 59, 59, tzinfo=UTC)
    card = ResearchCard(
        card_kind=CardKind.RANKING,
        title="Ranking Card",
        cutoff_at=cutoff,
        generated_from_report_id="report:test:1",
        research_risk_note="Research output only.",
        source_attribution="TrueAlpha Test Source",
        subjects=(
            CardSubject(
                subject_id="AAPL",
                display_name="AAPL · Apple Inc.",
                availability=AvailabilityStatus.AVAILABLE,
                claim_class=ClaimClass.EMPIRICALLY_VALIDATED,
                metrics=(
                    ResultValue(
                        label="p_gp",
                        value="18.254321",
                        cutoff_at=cutoff,
                        availability=AvailabilityStatus.AVAILABLE,
                    ),
                ),
            ),
        ),
    )
    localized_svg_html = (
        "<!DOCTYPE html><html><body style='width:1080px;height:1440px'>"
        "<article><h1>苹果公司估值卡片</h1>"
        "<p>AAPL · Apple Inc. 截至 2026-06-30</p>"
        "<p>市值/毛利约 18.3x，仅供参考，不构成投资建议。</p>"
        "<svg xmlns='http://www.w3.org/2000/svg' width='120' height='40'>"
        "<rect x='0' y='0' width='80' height='20' fill='#10B981'/></svg>"
        "</article></body></html>"
    )
    ok, violations = verify_card_html(card, localized_svg_html)
    assert ok, violations

    for bad_html, expected_code in (
        (
            localized_svg_html.replace("</article>", "<iframe src='//evil.example/x'></iframe></article>"),
            "forbidden_script_or_event_handler",
        ),
        (
            localized_svg_html.replace("<article>", "<article onload='fetch(1)'>"),
            "forbidden_script_or_event_handler",
        ),
        (
            localized_svg_html.replace("</article>", "<a href='&#106;avascript:alert(1)'>x</a></article>"),
            "forbidden_script_or_event_handler",
        ),
        (
            localized_svg_html.replace("<article>", "<style>@import url(https://evil.example/a.css);</style><article>"),
            "forbidden_external_url",
        ),
        (
            localized_svg_html.replace("</html>", "<style>@import url(https://evil.example/unclosed.css);</html>"),
            "forbidden_external_url",
        ),
        (
            localized_svg_html.replace("</svg>", "<title><img src=x onerror=alert(1)></title></svg>"),
            "forbidden_script_or_event_handler",
        ),
        (
            localized_svg_html.replace("<body", "<body background='https://evil.example/bg.png'"),
            "forbidden_external_url",
        ),
    ):
        ok_bad, bad_violations = verify_card_html(card, bad_html)
        assert not ok_bad
        assert expected_code in bad_violations


def test_verify_card_html_accepts_split_display_name_and_lists_governed_cards_with_company_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from truealpha_runtime.research_cards import build_card_prompt

    cutoff = datetime(2026, 11, 30, 5, 40, tzinfo=UTC)
    card = ResearchCard(
        card_kind=CardKind.COMPANY,
        title="WMT Study",
        cutoff_at=cutoff,
        generated_from_report_id="report:test:wmt",
        research_risk_note="Research output only.",
        source_attribution="TrueAlpha Test Source",
        subjects=(
            CardSubject(
                subject_id="company:cik:104169",
                display_name="WMT · Walmart, Inc.",
                availability=AvailabilityStatus.AVAILABLE,
                claim_class=ClaimClass.RESEARCH_HYPOTHESIS,
                metrics=(
                    ResultValue(
                        label="capital_adjusted_labor_efficiency",
                        value="1622670.03",
                        cutoff_at=cutoff,
                        availability=AvailabilityStatus.AVAILABLE,
                    ),
                ),
            ),
        ),
    )
    prompt = build_card_prompt(card)
    assert '"label_zh": "人均资本调整毛利 (GPPE)"' in prompt
    assert "no M/K suffix" not in prompt

    grouped_and_split_html = (
        "<!DOCTYPE html><html><body style='width:1080px;height:1440px'>"
        "<article><h1>WMT Study</h1>"
        "<span>WMT</span> <span>Walmart, Inc.</span>"
        "<p>人均资本调整毛利 (GPPE): 1.62M · 2026-11-30</p>"
        "</article></body></html>"
    )
    ok, violations = verify_card_html(card, grouped_and_split_html)
    assert ok, violations

    missing_name_part = grouped_and_split_html.replace("<span>Walmart, Inc.</span>", "")
    ok_name, v_name = verify_card_html(card, missing_name_part)
    assert not ok_name
    assert "missing_subject:company:cik:104169" in v_name

    # Verify list_research_cards and COMPANY alias resolution.
    from types import SimpleNamespace

    from llm_service.services import auth_service

    admin = auth_service.PrincipalRecord(principal_id="p:adm", tenant_id="t:1", principal_kind="administrator")
    app.dependency_overrides[_deps.require_principal] = lambda: admin
    monkeypatch.setattr(
        library_service,
        "with_mart_readonly",
        lambda fn, **_k: fn(
            SimpleNamespace(
                execute=lambda *_a, **_kw: None,
                fetchall=lambda: [
                    {
                        "card_id": card.card_id,
                        "card_kind": "company",
                        "subject_key": "company:cik:104169",
                        "subject_label": "WMT · Walmart, Inc.",
                        "title": "WMT Study",
                        "convention": "historical_cagr",
                        "universe": "all",
                        "cutoff_at": "2026-11-30T05:40:00Z",
                        "render_mode": "model_glm",
                        "model": "glm-5",
                        "recorded_at": "2026-12-08T01:00:00Z",
                        "total_count": 1,
                        "entity_id": "11111111-1111-1111-1111-111111111111",
                        "legacy_id": "issuer:cik:0000104169",
                        "current_ticker": "WMT",
                        "cik": "0000104169",
                    }
                ],
            )
        ),
    )
    try:
        listed = TestClient(app).get("/api/v1/library/cards?limit=10")
        assert listed.status_code == 200
        body = listed.json()
        assert body["total"] == 1
        assert body["cards"][0]["subject_key"] == "company:cik:104169"
        aliases = library_service._resolve_company_card_aliases("WMT", card, database_url="postgresql://unused")
        assert "company:cik:0000104169" in aliases
        assert "11111111-1111-1111-1111-111111111111" in aliases
    finally:
        app.dependency_overrides.clear()


def test_backtest_trigger_cli_uses_shared_contract(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    from truealpha_tools import backtest_trigger as cli

    seen: list[str] = []

    class _Cur:
        def execute(self, sql: str, params: Any = None) -> None:
            seen.append(sql)

        def fetchone(self) -> tuple[int]:
            return (99,)

        def __enter__(self) -> _Cur:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    class _Conn:
        def cursor(self) -> _Cur:
            return _Cur()

        def commit(self) -> None:
            return None

        def __enter__(self) -> _Conn:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    import psycopg

    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _Conn())
    rc = cli.main(
        [
            "--definition-resource",
            "large_model_value_v0_definition_1_1_0.json",
            "--release-manifest-id",
            "release-manifest:cli-1",
            "--idempotency-key",
            "cli-bt-1",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["request_id"] == 99 and payload["dedupe_key"] == "cli-bt-1"
    assert payload["release_manifest_id"] == "release-manifest:cli-1" and payload["exploratory"] is False
    assert seen and "ops.pipeline_trigger_requests" in seen[0]


def test_fetch_issuer_basic_info_falls_back_to_cik_when_duplicate_uuid_is_deduplicated() -> None:
    seen: list[tuple[str, Any]] = []

    class _FakeCur:
        def execute(self, sql: str, params: Any = None) -> None:
            seen.append((sql, params))

        def fetchone(self) -> dict[str, Any]:
            return {
                "canonical_name": "Exxon Mobil Corp.",
                "primary_ticker": "XOM",
                "primary_exchange": "NYSE",
                "cik": "0002115436",
                "sic": "2911",
                "sic_description": "Petroleum Refining",
                "sector_gics_or_sic": "Petroleum Refining",
                "fiscal_year_end": "1231",
                "state_of_incorporation": "NJ",
                "entity_type": "operating",
                "market_cap": "644843483947.52",
                "market_cap_confidence": "0.80",
                "shares_outstanding": "4079222444",
                "close_price": "158.08",
                "as_of_cutoff": "2026-11-26",
            }

    assert entities_service._extract_cik_candidates(
        ["720a8508-ada0-50ba-bfeb-0d563cae8dbb", "issuer:cik:0002115436", "company:cik:2115436"]
    ) == ["0002115436"]
    dto = entities_service._fetch_issuer_basic_info_from_cursor(
        _FakeCur(), ["720a8508-ada0-50ba-bfeb-0d563cae8dbb", "issuer:cik:0002115436"]
    )
    assert dto is not None and dto.primary_ticker == "XOM" and dto.cik == "0002115436"
    assert "cik = any" in seen[0][0] and seen[0][1][1] == ["0002115436"]


def test_lookup_governed_card_artifact_supports_wildcard_all_and_universe_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, Any]] = []
    stored_card = {"card_id": "card:" + "1" * 64, "card_kind": "company"}

    class _FakeCur:
        def execute(self, sql: str, params: Any = None) -> None:
            seen.append((sql, params))

        def fetchone(self) -> dict[str, Any]:
            return {"html": "<html>ok</html>", "render_mode": "model_glm", "card_json": stored_card}

    monkeypatch.setattr(library_service, "with_mart_readonly", lambda fn, **_k: fn(_FakeCur()))

    hit_all = library_service._lookup_governed_card_artifact(
        card_kind="company",
        subject_key="issuer:nvda",
        convention="historical_cagr",
        universe="all",
        database_url="postgresql://unused",
    )
    assert hit_all == ("<html>ok</html>", "model_glm", stored_card)
    assert seen[-1][1][3] is True

    hit_topt = library_service._lookup_governed_card_artifact(
        card_kind="ranking",
        subject_key="theme:large_model_value",
        convention="historical_cagr",
        universe="topt",
        database_url="postgresql://unused",
    )
    assert hit_topt == ("<html>ok</html>", "model_glm", stored_card)
    assert seen[-1][1][3] is False
    assert seen[-1][1][4] == ["topt", "universe-list:topt"]
    assert seen[-1][1][5] == "universe:topt-%"


def test_export_card_uses_all_universe_wildcard_and_verifies_stored_card_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from pathlib import Path

    fixtures_dir = Path(__file__).resolve().parents[3] / "common/runtime/tests/fixtures"
    if str(fixtures_dir) not in sys.path:
        sys.path.insert(0, str(fixtures_dir))
    from strategy_run_fixture import FixtureStrategyRunRepository  # type: ignore[import-not-found]
    from truealpha_runtime.research_cards import build_card
    from truealpha_runtime.research_report import (
        ReportSectionKind,
        ResearchReportKind,
        ResearchReportRequest,
        build_research_report,
    )
    from truealpha_runtime.research_report_mart import MartResearchReadRepository

    class _FakeModules:
        def supply_chain_exposure(self, **_k: Any) -> None:
            return None

        def analyst_ratings(self, **_k: Any) -> None:
            return None

    fake_repo = MartResearchReadRepository(
        strategy_repository=FixtureStrategyRunRepository(),
        issuer_modules=_FakeModules(),
    )
    principal = auth_service.PrincipalRecord(principal_id="principal:1", tenant_id="tenant:1", principal_kind="member")
    ctx = auth_service.access_context_for(principal)
    cutoff = datetime.fromisoformat("2026-06-30T23:59:59+00:00")
    stored_report = build_research_report(
        ResearchReportRequest(
            report_kind=ResearchReportKind.COMPANY,
            target_entity_ids=("issuer:nvda",),
            cutoff_at=cutoff,
            section_kinds=(
                ReportSectionKind.OPERATING_EFFICIENCY,
                ReportSectionKind.VALUATION,
                ReportSectionKind.STRATEGY_SUMMARY,
            ),
        ),
        fake_repo,
        context=ctx,
    )
    stored_card_dict = build_card(
        stored_report, library_service.CardKind.COMPANY, title="Stored Materialized Card"
    ).model_dump(mode="json")

    lookup_calls: list[dict[str, Any]] = []
    verified_against: list[str] = []

    def _fake_lookup(**kwargs: Any) -> tuple[str, str, dict[str, Any]]:
        lookup_calls.append(kwargs)
        return ("<html><body>materialized</body></html>", "model_glm", stored_card_dict)

    def _fake_verify(target_card: Any, html: str) -> tuple[bool, tuple[str, ...]]:
        verified_against.append(target_card.title)
        assert html == "<html><body>materialized</body></html>"
        return True, ()

    monkeypatch.setattr(library_service, "_lookup_governed_card_artifact", _fake_lookup)
    monkeypatch.setattr(library_service, "verify_card_html", _fake_verify)

    resp = library_service.export_or_render_card(
        ctx,
        library_service.CardExportRequest(
            card_kind=library_service.CardKind.COMPANY,
            issuer_id="issuer:nvda",
            cutoff="2026-06-30T23:59:59Z",
            format="html",
            persist=False,
        ),
        research_repo=fake_repo,
        database_url="postgresql://unused",
    )
    assert resp.rendered_html == "<html><body>materialized</body></html>"
    assert lookup_calls[0]["universe"] == "all"
    assert verified_against == ["Stored Materialized Card"]


def test_admin_triggers_support_card_materialization_and_deepening_while_retiring_library_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from llm_service.services import admin_service

    recorded: list[tuple[str, Any]] = []

    class _FakeCur:
        def execute(self, sql: str, params: Any = None) -> None:
            recorded.append((sql, params))

        def fetchone(self) -> dict[str, int]:
            return {"request_id": 91}

    monkeypatch.setattr(admin_service, "with_app_runtime", lambda fn, **_k: fn(_FakeCur()))
    member = auth_service.PrincipalRecord(principal_id="p:mem", tenant_id="t:1", principal_kind="member")
    admin = auth_service.PrincipalRecord(principal_id="p:adm", tenant_id="t:1", principal_kind="administrator")
    app.dependency_overrides[_deps.require_principal] = lambda: member
    try:
        denied = TestClient(app).post(
            "/api/v1/admin/triggers",
            json={"kind": "card_materialization", "card_kind": "company", "subject_key": "NVDA"},
        )
    finally:
        app.dependency_overrides.clear()
    assert denied.status_code == 403

    app.dependency_overrides[_deps.require_principal] = lambda: admin
    app.dependency_overrides[_deps.require_admin] = lambda: admin
    try:
        client = TestClient(app)
        retired = client.post(
            "/api/v1/library/cards/materialize",
            json={"card_kind": "company", "subject_key": "NVDA"},
        )
        assert retired.status_code == 404

        resp = client.post(
            "/api/v1/admin/triggers",
            json={
                "kind": "card_materialization",
                "card_kind": "company",
                "subject_key": "NVDA",
                "convention": "historical_cagr",
                "universe": "all",
                "idempotency_key": "card-mat-nvda-1",
            },
        )
        deep_resp = client.post(
            "/api/v1/admin/triggers",
            json={
                "kind": "deepening",
                "universe": "topt",
                "max_cells": 6,
                "token_budget": 120000,
                "idempotency_key": "deepen-topt-1",
            },
        )
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 202
    body = resp.json()
    assert body["request_id"] == 91
    assert body["kind"] == "card_materialization"
    assert body["job_name"] == "research_card_materialization_pipeline"
    assert body["dedupe_key"] == "card-mat-nvda-1"
    assert body["config"]["subject_key"] == "NVDA"

    assert deep_resp.status_code == 202
    deep_body = deep_resp.json()
    assert deep_body["kind"] == "deepening"
    assert deep_body["job_name"] == "deepen_uncertain_cells_pipeline"
    assert deep_body["config"]["universe"] == "topt"
    assert deep_body["config"]["max_cells"] == 6
    assert any("ops.pipeline_trigger_requests" in sql for sql, _ in recorded)
