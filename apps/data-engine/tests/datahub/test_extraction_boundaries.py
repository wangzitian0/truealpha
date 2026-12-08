"""Tests for Issue 9 (#2027) fixed-code vs LLM extraction boundary rebalancing."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from data_engine.contracts.standards import STANDARDS
from data_engine.datahub.capture_core import headcount, theme_purity
from data_engine.datahub.standards import (
    filing_extraction,
    listing_unit_ratio,
    segment_extraction,
    supply_chain_extraction,
)
from data_engine.sources import gateway, llm

pytestmark = pytest.mark.contract


class _Transport:
    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, _url: str, _headers: dict[str, str], body: bytes) -> tuple[int, bytes]:
        self.calls.append(json.loads(body))
        idx = min(len(self.calls) - 1, len(self.responses) - 1)
        payload = {
            "model": "glm-5.3-flash",
            "choices": [{"finish_reason": "stop", "message": {"content": self.responses[idx]}}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 20},
        }
        return 200, json.dumps(payload).encode()


def test_theme_purity_parses_segment_descriptions_and_enriches_from_raw_fetches() -> None:
    parts = [("Services", Decimal("100")), ("Other", Decimal("20"))]
    ref = 'accession=0000320193-26-000001 recall=llm-table segment_descriptions={"Services":"Cloud software"}'
    descs = theme_purity._descriptions_for(parts, ref)
    assert descs == ("Services: Cloud software", "Other")


def test_segment_extraction_llm_table_fallback_enforces_accounting_balance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm, "is_configured", lambda: True)
    monkeypatch.setattr(llm.settings, "llm_api_key", "test-key")
    monkeypatch.setattr(llm.settings, "llm_base_url", "https://example.invalid/v1")
    monkeypatch.setattr(gateway, "capacity_environment", lambda: "staging")

    class _NoWriteConn:
        def execute(self, *_a: Any, **_k: Any) -> Any:
            return self

        def fetchone(self) -> None:
            return None

    doc = filing_extraction.FilingDocument(
        cik=320193,
        accession="0000320193-26-000001",
        form="10-K",
        filing_date=date(2026, 2, 1),
        primary_document="doc.htm",
        url="https://example.invalid/doc.htm",
        body=b"<html><body>Note 11 Segment information: Cloud $700M, Hardware $300M.</body></html>",
    )
    oracle = segment_extraction.ConsolidatedRevenue(value=Decimal("1000000000"), period_end=date(2025, 12, 31))
    monkeypatch.setattr(segment_extraction, "fetch_annual_filing", lambda *_a, **_k: doc)
    monkeypatch.setattr(segment_extraction, "consolidated_revenue", lambda *_a, **_k: oracle)

    balanced_transport = _Transport(
        [
            json.dumps(
                {
                    "segments": [
                        {"name": "Cloud", "revenue_usd": "700000000", "description": "SaaS subscriptions"},
                        {"name": "Hardware", "revenue_usd": "300000000", "description": "Edge devices"},
                    ],
                    "reason": "matched note 11",
                }
            )
        ]
    )
    outcome = segment_extraction.extract_segment_revenue(
        320193,
        connection=_NoWriteConn(),
        http=None,
        gateway=None,
        standard=STANDARDS["segment_revenue"],
        cutoff=datetime(2026, 3, 1, tzinfo=UTC),
        write=False,
        model_transport=balanced_transport,
    )
    assert outcome.status == "resolved"
    assert outcome.extractor == "model:glm-5.3-flash"

    # Unbalanced segment sum fails closed with no_candidate even when LLM returned figures
    unbalanced_transport = _Transport(
        [
            json.dumps(
                {
                    "segments": [
                        {"name": "Cloud", "revenue_usd": "100000000"},
                        {"name": "Hardware", "revenue_usd": "200000000"},
                    ],
                    "reason": "partial",
                }
            )
        ]
    )
    bad = segment_extraction.extract_segment_revenue(
        320193,
        connection=_NoWriteConn(),
        http=None,
        gateway=None,
        standard=STANDARDS["segment_revenue"],
        cutoff=datetime(2026, 3, 1, tzinfo=UTC),
        write=False,
        model_transport=unbalanced_transport,
    )
    assert bad.status == "no_candidate"


def test_supply_chain_quote_tolerance_and_ticker_name_similarity() -> None:
    filing = (
        "Risk Factors: We rely on Taiwan Semiconductor Manufacturing Company Limited (TSMC) "
        "for 100% of our leading-edge wafer fabrication — no alternate foundry exists."
    )
    quoted_with_ellipsis_and_smart_quotes = (
        "“Taiwan Semiconductor Manufacturing Company Limited (TSMC)” ... "
        "for 100% of our leading-edge wafer fabrication – no alternate foundry exists."
    )
    assert supply_chain_extraction._quote_is_anchored(quoted_with_ellipsis_and_smart_quotes, filing) is True

    assert (
        supply_chain_extraction._entity_name_matches("Foxconn Interconnect Technology", ["Hon Hai Precision Industry"])
        is False
    )
    assert (
        supply_chain_extraction._entity_name_matches(
            "Taiwan Semiconductor Manufacturing Co., Ltd.",
            ["Taiwan Semiconductor Manufacturing Company Limited"],
        )
        is True
    )


def test_headcount_two_digit_dates_and_10k_pit_validation() -> None:
    assert filing_extraction._parse_headcount_value("42", None) == 42
    assert filing_extraction._parse_headcount_value("9", None) is None
    assert filing_extraction.parse_as_of("Dec. 31, 2025") == date(2025, 12, 31)
    assert filing_extraction.parse_as_of("12/31/2025") == date(2025, 12, 31)

    assert (
        headcount.is_eligible_headcount_row(
            knowable_at=datetime(2026, 2, 1, tzinfo=UTC),
            source="10k-extraction",
            evidence_ref="accession=0000320193-26-000001 form=10-K filed=2026-02-01",
            period_end=date(2026, 3, 1),  # after cited filing date -> PIT violation
        )
        is False
    )
    assert (
        headcount.is_eligible_headcount_row(
            knowable_at=datetime(2026, 2, 1, tzinfo=UTC),
            source="10k-extraction",
            evidence_ref="accession=0000320193-26-000001 form=10-K filed=2026-02-01",
            period_end=date(2025, 12, 31),
        )
        is True
    )


def test_listing_unit_ratio_llm_fallback_only_accepts_positive_decimal() -> None:
    sec = listing_unit_ratio.CoverSecurity(
        symbol="XYZ",
        title="American Depositary Shares (each evidencing one-fifth of one Class A Share)",
    )
    resolved = listing_unit_ratio.ratio_for_ticker(
        [sec],
        "XYZ",
        accession="0001-26-000001",
        form="20-F",
        filed=date(2026, 3, 1),
        llm_fallback=lambda _t, _sym, _r: Decimal("5"),
    )
    assert resolved.listing_units_per_share == Decimal("5")
    assert resolved.pattern == listing_unit_ratio.PATTERN_LLM_TITLE
    assert resolved.outcome == listing_unit_ratio.OUTCOME_PARSED

    # Zero/negative ratio from LLM fallback is refused cleanly
    rejected = listing_unit_ratio.ratio_for_ticker(
        [sec],
        "XYZ",
        accession="0001-26-000001",
        form="20-F",
        filed=date(2026, 3, 1),
        llm_fallback=lambda _t, _sym, _r: Decimal("-2"),
    )
    assert rejected.listing_units_per_share is None
    assert rejected.pattern == listing_unit_ratio.PATTERN_UNPARSED
