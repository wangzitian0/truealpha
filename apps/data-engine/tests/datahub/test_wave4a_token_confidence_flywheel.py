"""Focused tests for Wave 4A token-to-confidence flywheel (#1994)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from data_engine.config import settings
from data_engine.contracts.standards import STANDARDS
from data_engine.datahub.canonical_issuer import CanonicalIssuer
from data_engine.datahub.standards.deepening import run_uncertainty_deepening
from data_engine.datahub.standards.filing_extraction import extract_headcount
from data_engine.datahub.standards.planner import UniverseIssuer, deepening_cells
from data_engine.datahub.standards.supply_chain_extraction import (
    _edge_confidence,
    _load_issuer_graph_partners_with_evidence,
    corroborated_edge_confidence,
)
from data_engine.lanes import deepening as deepening_lane
from data_engine.sources import llm, model_decoding
from data_engine.sources.gateway import SourceGateway

pytestmark = pytest.mark.contract

CUTOFF = datetime(2026, 4, 1, tzinfo=UTC)


class _DummyCursor:
    def __init__(self, row: Any = None, rows: list[Any] | None = None) -> None:
        self._row = row
        self._rows = rows or []

    def fetchone(self) -> Any:
        return self._row

    def fetchall(self) -> list[Any]:
        return list(self._rows)


class _FakeCursorCtx:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn
        self._cur = _DummyCursor(None, [])

    def __enter__(self) -> _FakeCursorCtx:
        return self

    def __exit__(self, *_a: object) -> None:
        pass

    def execute(self, sql: str, params: Any = None) -> _DummyCursor:
        self._cur = self._conn.execute(sql, params)
        return self._cur

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cur.fetchall()


class _FakeConn:
    def __init__(self, resolver: Any = None) -> None:
        self.autocommit = False
        self.queries: list[tuple[str, Any]] = []
        self._resolver = resolver

    def cursor(self) -> _FakeCursorCtx:
        return _FakeCursorCtx(self)

    def execute(self, sql: str, params: Any = None) -> _DummyCursor:
        self.queries.append((sql, params))
        if self._resolver is not None:
            return self._resolver(sql, params)
        return _DummyCursor(None, [])

    def commit(self) -> None:
        pass


def test_exact_decoding_replay_bypasses_v1_null_and_caches_v2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    monkeypatch.setattr(settings, "llm_small_model", "glm-5.3-flash")
    sent_bodies: list[dict[str, Any]] = []
    stored_rows: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def _transport(_url: str, _headers: dict[str, str], body: bytes) -> tuple[int, bytes]:
        req = json.loads(body.decode("utf-8"))
        sent_bodies.append(req)
        ans = json.dumps({"value": 4200, "candidate_index": 0, "reason": "V2 resolved"})
        resp = {
            "model": req["model"],
            "choices": [{"finish_reason": "stop", "message": {"content": ans}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 25, "total_tokens": 125},
        }
        return 200, json.dumps(resp).encode("utf-8")

    # V1 null cached in model_invocations.
    v1_req = llm.build_chat_request(
        llm.HEADCOUNT_TASK,
        llm._headcount_user_content("Test Co", "10-K", [llm.Candidate(4200, "We have 4,200 full-time staff.")]),
        model="glm-5.3-flash",
        decoding=model_decoding.V1,
    )
    stored_rows.append(("inv:v1", v1_req, {"value": None, "candidate_index": None, "reason": "v1 declined"}))

    def _resolve(sql: str, params: Any) -> _DummyCursor:
        low = " ".join(sql.lower().split())
        if "from staging.model_invocations" in low and "select invocation_id" in low:
            # _replay passes pairs of (request_sha256, model) then model then questions.
            # Return matching row only if one of its requests matches a stored request sha256!
            for inv_id, req, decision in stored_rows:
                sha = llm._request_sha256(req)
                if sha in params:
                    return _DummyCursor((inv_id, decision, "rsha", 10, 5, sha, "zhipu", req["model"], req["model"]))
            return _DummyCursor(None)
        if "insert into staging.model_invocations" in low:
            req_json = json.loads(params[18])
            dec_json = json.loads(params[17])
            stored_rows.append((params[0], req_json, dec_json))
            return _DummyCursor(None)
        return _DummyCursor(None)

    conn = _FakeConn(_resolve)
    cands = [llm.Candidate(4200, "We have 4,200 full-time staff.")]

    # Default replay matches V1 null!
    r_v1 = llm.select_headcount(
        conn,
        cik=1234,
        accession="0001234-26-000001",
        form="10-K",
        issuer_label="Test Co",
        candidates=cands,
        caller="test",
        decoding=model_decoding.V2,
        exact_decoding_replay=False,
        transport=_transport,
    )
    assert r_v1.replayed is True
    assert r_v1.value is None
    assert len(sent_bodies) == 0

    # Escalated exact_decoding_replay=True with V2 bypasses cached V1 null and runs live V2!
    r_v2 = llm.select_headcount(
        conn,
        cik=1234,
        accession="0001234-26-000001",
        form="10-K",
        issuer_label="Test Co",
        candidates=cands,
        caller="test",
        decoding=model_decoding.V2,
        exact_decoding_replay=True,
        transport=_transport,
    )
    assert r_v2.replayed is False
    assert r_v2.value == 4200
    assert len(sent_bodies) == 1
    assert sent_bodies[0]["thinking"] == {"type": "enabled"}

    # Second V2 call replays V2 deterministically without another API call!
    r_v2_again = llm.select_headcount(
        conn,
        cik=1234,
        accession="0001234-26-000001",
        form="10-K",
        issuer_label="Test Co",
        candidates=cands,
        caller="test",
        decoding=model_decoding.V2,
        exact_decoding_replay=True,
        transport=_transport,
    )
    assert r_v2_again.replayed is True
    assert r_v2_again.value == 4200
    assert len(sent_bodies) == 1


def test_full_filing_headcount_fallback_resolves_verbatim_and_rejects_unanchored() -> None:
    filing_text = (
        "Item 1. Business. Our workforce spans 18 countries. As of December 31, 2025, our global team stood at "
        "14,850 regular full-time personnel across operations and engineering."
    )
    # 1. Hallucinated quote rejected fail-closed.
    bad_parsed = llm._parse_filing_headcount(
        json.dumps(
            {
                "value": 14850,
                "as_of": "2025-12-31",
                "evidence_quote": "We employed 14,850 people.",
                "reason": "hallucinated quote",
            }
        ),
        filing_text,
    )
    assert bad_parsed["value"] is None

    # 2. Mismatched figure rejected fail-closed.
    mismatch_parsed = llm._parse_filing_headcount(
        json.dumps(
            {
                "value": 99999,
                "as_of": "2025-12-31",
                "evidence_quote": "our global team stood at 14,850 regular full-time personnel",
                "reason": "bad number",
            }
        ),
        filing_text,
    )
    assert mismatch_parsed["value"] is None

    # 3. Verbatim-anchored exact quote succeeds.
    good_parsed = llm._parse_filing_headcount(
        json.dumps(
            {
                "value": 14850,
                "as_of": "2025-12-31",
                "evidence_quote": "our global team stood at 14,850 regular full-time personnel",
                "reason": "verbatim match",
            }
        ),
        filing_text,
    )
    assert good_parsed["value"] == 14850
    assert good_parsed["as_of"] == "2025-12-31"


def test_company_guidance_parser_verifies_verbatim_quote_and_ranges() -> None:
    filing = (
        "Fiscal 2026 Outlook: Management expects full-year GAAP EPS growth between 16% and 20% "
        "driven by AI infrastructure demand and gross margin expansion."
    )
    ok = llm._parse_company_guidance(
        json.dumps(
            {
                "growth_pct": 18.0,
                "metric_basis": "eps_growth",
                "fiscal_period": "FY2026",
                "evidence_quote": "Management expects full-year GAAP EPS growth between 16% and 20%",
                "reason": "midpoint of stated EPS growth range",
            }
        ),
        filing,
    )
    assert ok["growth_pct"] == "18.0"
    assert ok["metric_basis"] == "eps_growth"

    hallucinated = llm._parse_company_guidance(
        json.dumps(
            {
                "growth_pct": 45.0,
                "metric_basis": "eps_growth",
                "fiscal_period": "FY2026",
                "evidence_quote": "Management expects full-year GAAP EPS growth between 16% and 20%",
                "reason": "outside range",
            }
        ),
        filing,
    )
    assert hallucinated["growth_pct"] is None


def test_corroborated_supply_chain_edge_crosses_high_confidence_threshold() -> None:
    issuer_uuid = str(uuid.uuid5(uuid.NAMESPACE_DNS, "issuer-a"))
    partner_uuid = str(uuid.uuid5(uuid.NAMESPACE_DNS, "partner-b"))
    d = date(2026, 2, 1)

    single = _edge_confidence(issuer_uuid, "0001-26-0001", "Partner B", "supplier", d, cutoff=CUTOFF)
    corroborated = corroborated_edge_confidence(
        issuer_uuid,
        "raw.fetches:101",
        "raw.fetches:202",
        "Partner B",
        "supplier",
        d,
        d,
        cutoff=CUTOFF,
    )
    assert single < Decimal("0.65")
    assert corroborated >= Decimal("0.80")

    issuer = CanonicalIssuer(issuer_id=issuer_uuid, legacy_id="issuer:cik:0000001001", ticker="AAA")

    def _resolve(sql: str, _params: Any) -> _DummyCursor:
        low = " ".join(sql.lower().split())
        if "r.raw_ref is distinct from" in low:
            # Partner B's filing independently asserts Partner B supplies AAA.
            return _DummyCursor(rows=[(partner_uuid, issuer_uuid, "raw.fetches:202", d, "2002")])
        if "from staging.entity_relations r" in low:
            return _DummyCursor(
                rows=[
                    (
                        partner_uuid,
                        issuer_uuid,
                        single,
                        "25",
                        "Partner B",
                        "Issuer A",
                        "We buy from Partner B.",
                        "raw.fetches:101",
                        d,
                    )
                ]
            )
        return _DummyCursor(rows=[])

    partners, _ev = _load_issuer_graph_partners_with_evidence(
        _FakeConn(_resolve),
        issuer=issuer,
        cutoff=CUTOFF,
        cutoff_date=CUTOFF.date(),
        current_raw_ref="raw.fetches:101",
    )
    assert len(partners) == 1
    assert partners[0].confidence >= Decimal("0.80")


def test_deepening_cells_priority_and_budget_and_dagster_defs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    iss1 = UniverseIssuer("issuer:cik:0000001001", "AAA", "lst:1", 1001)
    iss2 = UniverseIssuer("issuer:cik:0000002002", "BBB", "lst:2", 2002)
    iss3 = UniverseIssuer("issuer:cik:0000003003", "CCC", "lst:3", 3003)

    def _resolve(sql: str, _params: Any) -> _DummyCursor:
        low = " ".join(sql.lower().split())
        if "to_regclass" in low:
            target = _params[0] if _params else sql.split("'")[1]
            return _DummyCursor((target,))
        if "from mart.oracle_outcomes" in low:
            return _DummyCursor(rows=[("lst:1", "headcount", "sec_10k")])
        if "from staging.model_invocations" in low:
            return _DummyCursor(rows=[(2002, "supply_chain", "glm-5.3-flash", "0002-26-1")])
        if "from mart.cell_confidence" in low:
            return _DummyCursor(rows=[("lst:3", "supply_chain", Decimal("0.51"))])
        if "from staging.company_guidance_facts" in low:
            return _DummyCursor(rows=[(1001,), (2002,)])
        return _DummyCursor(rows=[])

    picked = deepening_cells(_FakeConn(_resolve), [iss1, iss2, iss3], cutoff=CUTOFF, max_cells=10)
    assert [(c.issuer.ticker, c.standard, c.reason) for c in picked] == [
        ("AAA", "employees_total", "oracle_disagree"),
        ("BBB", "supply_chain", "v1_declined"),
        ("CCC", "supply_chain", "low_confidence"),
        ("CCC", "company_guidance", "missing_guidance"),
    ]

    # Verify token_budget stops subsequent cells cleanly.
    monkeypatch.setattr(
        "data_engine.datahub.standards.deepening._deepen_one_candidate",
        lambda *_a, **_k: ("resolved", 600),
    )
    report = run_uncertainty_deepening(
        _FakeConn(_resolve),
        cutoff=CUTOFF,
        issuers=[iss1, iss2, iss3],
        max_cells=4,
        token_budget=600,
        http=object(),
    )
    assert report.candidates == 4
    assert report.resolved == 1
    assert report.deferred == 3
    assert report.tokens_used == 600
    assert report.cells[1]["status"] == "deferred_budget"

    # Dagster definition builds cleanly with zero config schema errors.
    defs = deepening_lane.build_definitions("local")
    assert {j.name for j in defs.jobs or ()} == {"deepen_uncertain_cells_pipeline"}


def test_extract_headcount_fallback_end_to_end(monkeypatch: pytest.MonkeyPatch) -> None:
    from data_engine.datahub.standards import filing_extraction

    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    html_body = (
        b"<html><body><p>Our organization comprises 23,400 dedicated professionals globally "
        b"as of December 31, 2025.</p></body></html>"
    )
    doc = filing_extraction.FilingDocument(
        cik=4444,
        accession="0004444-26-000001",
        form="10-K",
        filing_date=date(2026, 2, 15),
        primary_document="doc.htm",
        url="https://example.com/doc.htm",
        body=html_body,
    )
    monkeypatch.setattr(filing_extraction, "require_annual_filing", lambda *_a, **_k: doc)

    def _transport(_url: str, _headers: dict[str, str], body: bytes) -> tuple[int, bytes]:
        req = json.loads(body.decode("utf-8"))
        resp = {
            "model": req["model"],
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {
                                "value": 23400,
                                "as_of": "2025-12-31",
                                "evidence_quote": "Our organization comprises 23,400 dedicated professionals globally",
                                "reason": "verbatim total",
                            }
                        )
                    },
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
        }
        return 200, json.dumps(resp).encode("utf-8")

    conn = _FakeConn()
    outcome = extract_headcount(
        4444,
        connection=conn,
        http=object(),
        gateway=SourceGateway(conn, caller="test"),
        standard=STANDARDS["employees_total"],
        cutoff=CUTOFF,
        write=False,
        model_transport=_transport,
        decoding=model_decoding.V2,
        exact_decoding_replay=True,
    )
    assert outcome.status == "resolved"
    assert outcome.value == 23400


def test_select_deepening_candidates_reserves_guidance_slots_and_backfills() -> None:
    """Missing guidance must not be starved by low_confidence overflow (#2012)."""
    issuers = [UniverseIssuer(f"issuer:cik:{i:010d}", f"T{i}", f"lst:{i}", 1000 + i) for i in range(12)]
    low_conf_rows = [(f"lst:{i}", "supply_chain", Decimal("0.40")) for i in range(12)]

    def _resolve_all_missing(sql: str, params: Any) -> _DummyCursor:
        low = " ".join(sql.lower().split())
        if "to_regclass" in low:
            target = params[0] if params else sql.split("'")[1]
            return _DummyCursor((target,))
        if "from mart.cell_confidence" in low:
            return _DummyCursor(rows=low_conf_rows)
        return _DummyCursor(rows=[])

    picked = deepening_cells(_FakeConn(_resolve_all_missing), issuers, cutoff=CUTOFF, max_cells=8)
    assert len(picked) == 8
    reasons = [c.reason for c in picked]
    assert reasons.count("low_confidence") == 6
    assert reasons.count("missing_guidance") == 2

    def _resolve_one_missing(sql: str, params: Any) -> _DummyCursor:
        low = " ".join(sql.lower().split())
        if "to_regclass" in low:
            target = params[0] if params else sql.split("'")[1]
            return _DummyCursor((target,))
        if "from mart.cell_confidence" in low:
            return _DummyCursor(rows=low_conf_rows)
        if "from staging.company_guidance_facts" in low:
            return _DummyCursor(rows=[(1000 + i,) for i in range(1, 12)])
        return _DummyCursor(rows=[])

    backfilled = deepening_cells(_FakeConn(_resolve_one_missing), issuers, cutoff=CUTOFF, max_cells=8)
    assert len(backfilled) == 8
    backfill_reasons = [c.reason for c in backfilled]
    assert backfill_reasons.count("missing_guidance") == 1
    assert backfill_reasons.count("low_confidence") == 7

    # Missing guidance reserves slots against high-priority oracle_disagree + v1_declined via non_guidance_cap (#2068).
    def _resolve_high_priority(sql: str, params: Any) -> _DummyCursor:
        low = " ".join(sql.lower().split())
        if "to_regclass" in low:
            target = params[0] if params else sql.split("'")[1]
            return _DummyCursor((target,))
        if "from staging.company_guidance_facts" in low:
            return _DummyCursor(rows=[(1000 + i,) for i in range(10)])
        if "from mart.oracle_outcomes" in low:
            return _DummyCursor(rows=[(f"lst:{i}", "headcount", "sec_10k") for i in range(5)])
        if "from staging.model_invocations" in low and "v1_declined" not in low and "coalesce(decision" in low:
            return _DummyCursor(rows=[(1005 + i, "supply_chain", "glm", "acc") for i in range(3)])
        return _DummyCursor(rows=[])

    # When no guidance is missing (10/12 already recorded, wait 1010 & 1011 missing), 2 guidance slots are reserved.
    reserved = deepening_cells(_FakeConn(_resolve_high_priority), issuers, cutoff=CUTOFF, max_cells=8)
    assert len(reserved) == 8
    reserved_reasons = [c.reason for c in reserved]
    assert reserved_reasons.count("oracle_disagree") == 5
    assert reserved_reasons.count("v1_declined") == 1
    assert reserved_reasons.count("missing_guidance") == 2

    # When ALL guidance facts are present, overflow fills all 8 slots with oracle_disagree + v1_declined.
    def _resolve_no_missing(sql: str, params: Any) -> _DummyCursor:
        low = " ".join(sql.lower().split())
        if "to_regclass" in low:
            target = params[0] if params else sql.split("'")[1]
            return _DummyCursor((target,))
        if "from staging.company_guidance_facts" in low:
            return _DummyCursor(rows=[(1000 + i,) for i in range(12)])
        if "from mart.oracle_outcomes" in low:
            return _DummyCursor(rows=[(f"lst:{i}", "headcount", "sec_10k") for i in range(5)])
        if "from staging.model_invocations" in low and "coalesce(decision" in low:
            return _DummyCursor(rows=[(1005 + i, "supply_chain", "glm", "acc") for i in range(3)])
        return _DummyCursor(rows=[])

    high_prio = deepening_cells(_FakeConn(_resolve_no_missing), issuers, cutoff=CUTOFF, max_cells=8)
    assert len(high_prio) == 8
    assert [c.reason for c in high_prio] == ["oracle_disagree"] * 5 + ["v1_declined"] * 3
