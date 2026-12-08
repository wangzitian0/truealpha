"""Focused tests for 8-K/EX-99.1 guidance extraction, dollar-range Decimal math, planner dedup, and 180d freshness."""

from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from data_engine.datahub.standards import deepening, filing_extraction, planner
from data_engine.datahub.strategy_bridge import COMPANY_GUIDANCE_MAX_AGE_DAYS, IssuerInput, _with_company_guidance
from data_engine.sources import llm

pytestmark = pytest.mark.contract

CUTOFF = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
SAMPLES_DIR = Path(__file__).resolve().parents[2] / "samples" / "filings"


class _FakeCursor:
    def __init__(
        self,
        handler: Any | None = None,
        rows: list[tuple[Any, ...]] | None = None,
        one: tuple[Any, ...] | None = None,
    ) -> None:
        self._handler = handler
        self._rows = rows or []
        self._one = one

    def execute(self, sql: str, params: Any = None) -> _FakeCursor:
        if self._handler is None:
            return self
        res = self._handler(sql, params)
        self._rows = res._rows
        self._one = res._one
        return self

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._one if self._one is not None else (self._rows[0] if self._rows else None)


class _FakeConn:
    def __init__(self, handler: Any) -> None:
        self._handler = handler

    def execute(self, sql: str, params: Any = None) -> _FakeCursor:
        return self._handler(sql, params)

    def cursor(self) -> Any:
        return nullcontext(_FakeCursor(handler=self._handler))


def test_latest_guidance_filings_picks_ex991_from_8k_item_202_and_falls_back_to_10k() -> None:
    nvda_html = (SAMPLES_DIR / "NVDA_8K_GUIDANCE_000104581024000113.html").read_bytes()
    submissions = {
        "filings": {
            "recent": {
                "form": ["8-K", "10-K"],
                "filingDate": ["2026-05-20", "2026-02-25"],
                "accessionNumber": ["0001045810-26-000113", "0001045810-26-000021"],
                "primaryDocument": ["nvda8k.htm", "nvda10k.htm"],
                "items": [["2.02", "9.01"], []],
            },
            "files": [],
        }
    }
    index_json = {
        "directory": {
            "item": [
                {"name": "nvda8k.htm"},
                {"name": "nvda-ex991.htm"},
                {"name": "index.json"},
            ]
        }
    }

    class _FakeResp:
        def __init__(self, content: bytes) -> None:
            self.content = content

        def raise_for_status(self) -> None:
            return None

    class _FakeHttp:
        def get(self, url: str, **_kwargs: Any) -> _FakeResp:
            if "submissions/" in url:
                return _FakeResp(json.dumps(submissions).encode())
            if url.endswith("index.json"):
                return _FakeResp(json.dumps(index_json).encode())
            if url.endswith("nvda-ex991.htm"):
                return _FakeResp(nvda_html)
            if url.endswith("nvda10k.htm"):
                return _FakeResp(b"<html><body>10-K body</body></html>")
            raise AssertionError(f"unexpected url: {url}")

    docs = filing_extraction.latest_guidance_filings(
        1045810,
        http=_FakeHttp(),
        cutoff=CUTOFF,
    )
    assert [d.form for d in docs] == ["8-K", "10-K"]
    assert docs[0].primary_document == "nvda-ex991.htm"
    assert docs[0].body == nvda_html


def test_parse_company_guidance_dollar_range_decimal_math_and_stale_period_guard() -> None:
    text = (
        "Outlook for Second Quarter of Fiscal 2027: Revenue is expected to be $28.0 billion to $29.0 billion. "
        "Earlier fiscal 2022 results were lower."
    )
    accepted = llm._parse_company_guidance(
        json.dumps(
            {
                "growth_pct": None,
                "guided_low": 28.0,
                "guided_high": 29.0,
                "guided_unit": "usd_billion",
                "prior_base_value": None,
                "metric_basis": "revenue_growth",
                "fiscal_period": "Q2 FY2027",
                "evidence_quote": "Revenue is expected to be $28.0 billion to $29.0 billion.",
                "reason": "dollar outlook against prior comparable revenue",
            }
        ),
        text,
        prior_baselines={"revenue_growth": Decimal("20000000000")},
        reference_year=2026,
    )
    assert accepted["outcome"] == "accepted"
    assert accepted["growth_pct"] == "42.50"
    assert accepted["metric_basis"] == "revenue_growth"

    stale = llm._parse_company_guidance(
        json.dumps(
            {
                "growth_pct": None,
                "guided_low": 28.0,
                "guided_high": 29.0,
                "guided_unit": "usd_billion",
                "metric_basis": "revenue_growth",
                "fiscal_period": "FY2022",
                "evidence_quote": "Revenue is expected to be $28.0 billion to $29.0 billion.",
                "reason": "historical year should fail forward check",
            }
        ),
        text,
        prior_baselines={"revenue_growth": Decimal("20000000000")},
        reference_year=2026,
    )
    assert stale["outcome"] == "invalid"
    assert stale["growth_pct"] is None

    unanchored = llm._parse_company_guidance(
        json.dumps(
            {
                "growth_pct": None,
                "guided_low": 35.0,
                "guided_high": 36.0,
                "guided_unit": "usd_billion",
                "metric_basis": "revenue_growth",
                "fiscal_period": "Q2 FY2027",
                "evidence_quote": "Revenue is expected to be $28.0 billion to $29.0 billion.",
                "reason": "wrong numbers",
            }
        ),
        text,
        prior_baselines={"revenue_growth": Decimal("20000000000")},
        reference_year=2026,
    )
    assert unanchored["outcome"] == "invalid"

    abstained = llm._parse_company_guidance(
        json.dumps(
            {
                "growth_pct": None,
                "guided_low": None,
                "metric_basis": None,
                "fiscal_period": None,
                "evidence_quote": "",
                "reason": "no forward guidance",
            }
        ),
        text,
        reference_year=2026,
    )
    assert abstained["outcome"] == "abstained"


def test_planner_skips_abstained_guidance_and_deepening_skips_duplicate_accession(
    monkeypatch: Any,
) -> None:
    iss = planner.UniverseIssuer("issuer:cik:0001045810", "NVDA", "lst:nvda", 1045810)

    def _planner_sql(sql: str, params: Any) -> _FakeCursor:
        low = " ".join(sql.lower().split())
        if "to_regclass" in low:
            return _FakeCursor(one=(params[0],))
        if "from staging.model_invocations" in low and "standard = 'company_guidance'" in low:
            return _FakeCursor(rows=[(1045810,)])
        return _FakeCursor(rows=[])

    picked = planner.deepening_cells(_FakeConn(_planner_sql), [iss], cutoff=CUTOFF, max_cells=5)
    assert picked == []

    # Already-recorded (cik, accession) short-circuits without calling LLM.
    doc = filing_extraction.FilingDocument(
        cik=1045810,
        accession="000104581026000113",
        form="8-K",
        filing_date=date(2026, 5, 20),
        primary_document="ex991.htm",
        url="https://example.com/ex991.htm",
        body=b"<p>guidance</p>",
    )
    monkeypatch.setattr(deepening, "latest_guidance_filings", lambda *_a, **_k: [doc])
    llm_called = False

    def _boom(*_a: Any, **_k: Any) -> Any:
        nonlocal llm_called
        llm_called = True
        raise AssertionError("LLM should not be called for recorded accession")

    monkeypatch.setattr(llm, "extract_company_guidance", _boom)

    def _dedup_sql(sql: str, params: Any) -> _FakeCursor:
        low = " ".join(sql.lower().split())
        if "to_regclass" in low:
            return _FakeCursor(one=(params[0],))
        if "from staging.company_guidance_facts" in low and "evidence_ref like" in low:
            return _FakeCursor(one=(1,))
        return _FakeCursor(rows=[])

    cand = planner.DeepeningCandidate(iss, "company_guidance", "missing_guidance")
    status, spent = deepening._deepen_one_candidate(
        _FakeConn(_dedup_sql),
        cand,
        cutoff=CUTOFF,
        http=object(),
        gateway=object(),  # type: ignore[arg-type]
        store=None,
        object_store=None,
        transport=None,
        model="glm-5",
    )
    assert status == "resolved"
    assert spent == 0
    assert not llm_called


def test_strategy_bridge_filters_company_guidance_to_180_days() -> None:
    captured_params: list[Any] = []

    def _bridge_sql(sql: str, params: Any) -> _FakeCursor:
        low = " ".join(sql.lower().split())
        if "to_regclass" in low:
            return _FakeCursor(one=(params[0],))
        if "from staging.company_guidance_facts" in low:
            captured_params.append((sql, params))
            return _FakeCursor(rows=[])
        return _FakeCursor(rows=[])

    inputs = [IssuerInput(issuer_id="issuer:cik:0001045810", records={}, knowable_at={})]
    out = _with_company_guidance(_FakeConn(_bridge_sql), inputs, cutoff=CUTOFF)
    assert len(out) == 1
    assert len(captured_params) == 1
    sql_text, sql_params = captured_params[0]
    assert "knowable_at >=" in sql_text.lower()
    assert len(sql_params) == 2
    assert COMPANY_GUIDANCE_MAX_AGE_DAYS == 180
    assert (sql_params[0] - sql_params[1]).days == 180
