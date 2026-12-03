"""Regression tests for headcount filing oracle mass attribution (#1987)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from data_engine.contracts.sentinel_known_answers import SentinelKnownAnswer
from data_engine.datahub.confidence_report import (
    OriginValue,
    classify_cell,
    family_policy,
)
from data_engine.datahub.oracle_outcomes import (
    OracleRowsBySubject,
    compare_known_answer,
    oracle_outcome_mass_by_origin,
)

pytestmark = pytest.mark.contract

CUTOFF = datetime(2026, 11, 1, 22, 0, tzinfo=UTC)
KNOWABLE = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)


def test_headcount_filing_oracle_mass_reaches_sec_10k_without_polluting_company_facts() -> None:
    answer = SentinelKnownAnswer(
        answer_id="aapl-headcount-fy2025",
        ticker="AAPL",
        issuer_id="issuer:cik:0000320193",
        cik="0000320193",
        metric="headcount",
        period_end="2025-09-27",
        accession="0000320193-25-000079",
        kind="numeric",
        expected_value="166000",
        relative_tolerance="0.01",
        source_citation="FY2025 Form 10-K Item 1",
    )
    agree_outcome = compare_known_answer(
        answer,
        Decimal("166000"),
        subject_id=answer.issuer_id,
        actual_period_end="2025-09-27",
        observation_id="obs:hc:1",
        knowable_at=KNOWABLE,
        policy_tolerance=Decimal("0.01"),
    )

    totals = oracle_outcome_mass_by_origin([agree_outcome], cutoff=CUTOFF)
    assert totals["origin:sec-10k:v1:headcount"] == (Decimal("1"), Decimal("0"))
    assert "origin:sec-company-facts:v1" not in totals
    assert "origin:sec-company-facts:v1:headcount" not in totals

    origin = OriginValue(
        origin_id="origin:headcount:10k-extraction",
        source_id="10k-extraction",
        lineage="sec-10k",
        value="166000",
        knowable_at=KNOWABLE,
        observation_id="obs:hc:1",
    )
    baseline = classify_cell(
        family_policy("headcount"),
        answer.issuer_id,
        [origin],
        CUTOFF,
    )
    with_agree = classify_cell(
        family_policy("headcount"),
        answer.issuer_id,
        [origin],
        CUTOFF,
        outcome_mass_by_origin=totals,
        oracle_outcomes=OracleRowsBySubject([agree_outcome]),
    )
    assert with_agree.confidence > baseline.confidence

    disagree_outcome = compare_known_answer(
        answer,
        Decimal("100000"),
        subject_id=answer.issuer_id,
        actual_period_end="2025-09-27",
        observation_id="obs:hc:2",
        knowable_at=KNOWABLE,
        policy_tolerance=Decimal("0.01"),
    )
    disagree_totals = oracle_outcome_mass_by_origin([disagree_outcome], cutoff=CUTOFF)
    assert disagree_totals["origin:sec-10k:v1:headcount"] == (Decimal("0"), Decimal("1"))
    assert "origin:sec-company-facts:v1" not in disagree_totals
