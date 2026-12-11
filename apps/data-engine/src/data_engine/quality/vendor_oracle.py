"""Re-derive mart financial facts from SEC company-facts to detect reporting drift."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from factors.snapshot_inputs import OperatingBranch

from data_engine.datahub.capture_core.concept_mapping import DEFAULT_RULESET
from data_engine.datahub.capture_core.source_registrations import AsOfAxis, knowable_instant
from data_engine.sources import sec

_ANNUAL_MINIMUM_DAYS = 350


def _ruleset_us_gaap_concepts(*fields: str, extra: Sequence[str] = ()) -> tuple[str, ...]:
    concepts = [
        item.concept
        for field in fields
        if (mapping := DEFAULT_RULESET.mapping_for(field)) is not None
        for item in mapping.concepts
        if item.taxonomy == "us-gaap"
    ]
    return tuple(dict.fromkeys([*concepts, *extra]))


_EXTRA_REVENUE = (
    "SalesRevenueNet",
    "SalesRevenueGoodsNet",
    "SalesRevenueServicesNet",
    "PremiumsEarnedNet",
    "FinancialServicesRevenue",
    "HealthCareOrganizationRevenue",
    "OperatingLeasesIncomeStatementLeaseRevenue",
)
_REVENUE_CONCEPTS = _ruleset_us_gaap_concepts(
    "revenue", "bank_revenue", "interest_income_expense_net", "noninterest_income", extra=_EXTRA_REVENUE
)
_COGS_CONCEPTS = _ruleset_us_gaap_concepts("cost_of_revenue")
_TOTAL_INSURANCE_EXPENSE_CONCEPTS = frozenset({"BenefitsLossesAndExpenses"})
_INSURANCE_CLAIMS_CONCEPTS = _ruleset_us_gaap_concepts("insurance_claims")
_PURE_INSURANCE_CLAIMS_CONCEPTS = tuple(
    c for c in _INSURANCE_CLAIMS_CONCEPTS if c not in _TOTAL_INSURANCE_EXPENSE_CONCEPTS
)
_ASSETS_CONCEPTS = _ruleset_us_gaap_concepts("total_assets")


@dataclass(frozen=True)
class VendorFact:
    value: Decimal
    period_end: date
    concept: str
    filed: date


def ticker_cik_index(user_agent: str) -> dict[str, int]:
    with sec.client(user_agent=user_agent, timeout=90.0) as http:
        return sec.ticker_cik_index(http)


def company_facts(cik: int, user_agent: str) -> dict[str, Any]:
    with sec.client(user_agent=user_agent, timeout=90.0) as http:
        return sec.fetch_company_facts(cik, http)


def _is_knowable(filed: date, cutoff: date | datetime) -> bool:
    if isinstance(cutoff, datetime):
        return knowable_instant(AsOfAxis.ACCESSION, filed) <= cutoff
    return filed <= cutoff


def _annual_entries(
    facts: dict[str, Any], concept: str, unit: str, cutoff: date | datetime
) -> Iterable[tuple[date, Decimal, date]]:
    entries = facts.get("facts", {}).get("us-gaap", {}).get(concept, {}).get("units", {}).get(unit) or []
    for entry in entries:
        filed_raw, end_raw, start_raw, value_raw = (
            entry.get("filed"),
            entry.get("end"),
            entry.get("start"),
            entry.get("val"),
        )
        if not filed_raw or not end_raw or value_raw is None:
            continue
        try:
            filed, end = date.fromisoformat(filed_raw), date.fromisoformat(end_raw)
            if start_raw is not None and (end - date.fromisoformat(start_raw)).days < _ANNUAL_MINIMUM_DAYS:
                continue
            value = Decimal(str(value_raw))
        except (InvalidOperation, ValueError):
            continue
        if _is_knowable(filed, cutoff):
            yield end, value, filed


def latest_across_variants(
    facts: dict[str, Any], concepts: Sequence[str], unit: str, cutoff: date | datetime
) -> VendorFact | None:
    best: VendorFact | None = None
    for concept in concepts:
        for period_end, value, filed in _annual_entries(facts, concept, unit, cutoff):
            if best is None or period_end > best.period_end:
                best = VendorFact(value=value, period_end=period_end, concept=concept, filed=filed)
    return best


def revenue(facts: dict[str, Any], cutoff: date | datetime) -> VendorFact | None:
    return latest_across_variants(facts, _REVENUE_CONCEPTS, "USD", cutoff)


def total_assets(facts: dict[str, Any], cutoff: date | datetime) -> VendorFact | None:
    return latest_across_variants(facts, _ASSETS_CONCEPTS, "USD", cutoff)


def _insurance_gross_profit(
    facts: dict[str, Any],
    cutoff: date | datetime,
    *,
    direct: VendorFact | None,
    revenue_by_period: dict[date, tuple[Decimal, date]],
    latest_rev_end: date | None,
) -> VendorFact | None:
    if direct is not None:
        return direct
    if latest_rev_end is None:
        return None
    rev_val, rev_filed = revenue_by_period[latest_rev_end]
    pure_claims = _all_periods(facts, _PURE_INSURANCE_CLAIMS_CONCEPTS, cutoff)
    if latest_rev_end in pure_claims:
        claims_val, claims_filed = pure_claims[latest_rev_end]
        cost_by_period = _all_periods(facts, _COGS_CONCEPTS, cutoff)
        if latest_rev_end in cost_by_period:
            cost_val, cost_filed = cost_by_period[latest_rev_end]
            return VendorFact(
                value=rev_val - claims_val - cost_val,
                period_end=latest_rev_end,
                concept="Revenues-InsuranceClaims-CostOfRevenue",
                filed=max(rev_filed, claims_filed, cost_filed),
            )
        return VendorFact(
            value=rev_val - claims_val,
            period_end=latest_rev_end,
            concept="Revenues-InsuranceClaims",
            filed=max(rev_filed, claims_filed),
        )
    total_expenses = _all_periods(facts, tuple(_TOTAL_INSURANCE_EXPENSE_CONCEPTS), cutoff)
    if latest_rev_end in total_expenses:
        exp_val, exp_filed = total_expenses[latest_rev_end]
        return VendorFact(
            value=rev_val - exp_val,
            period_end=latest_rev_end,
            concept="Revenues-InsuranceExpenses",
            filed=max(rev_filed, exp_filed),
        )
    return None


def gross_profit(
    facts: dict[str, Any],
    cutoff: date | datetime,
    *,
    branch: OperatingBranch = OperatingBranch.NON_FINANCIAL,
) -> VendorFact | None:
    direct = latest_across_variants(facts, ("GrossProfit",), "USD", cutoff)
    revenue_by_period = _all_periods(facts, _REVENUE_CONCEPTS, cutoff)
    latest_rev_end = max(revenue_by_period) if revenue_by_period else None
    if latest_rev_end is not None and direct is not None and direct.period_end != latest_rev_end:
        direct = None
    if branch is OperatingBranch.INSURANCE:
        return _insurance_gross_profit(
            facts,
            cutoff,
            direct=direct,
            revenue_by_period=revenue_by_period,
            latest_rev_end=latest_rev_end,
        )
    cost_by_period = _all_periods(facts, _COGS_CONCEPTS, cutoff)
    target_ends = {latest_rev_end} if latest_rev_end is not None else set(revenue_by_period)
    shared = target_ends & set(cost_by_period)
    derived: VendorFact | None = None
    if shared:
        end = max(shared)
        (rev_val, rev_filed), (cost_val, cost_filed) = revenue_by_period[end], cost_by_period[end]
        derived = VendorFact(
            value=rev_val - cost_val,
            period_end=end,
            concept="Revenues-CostOfRevenue",
            filed=max(rev_filed, cost_filed),
        )
    candidates = [item for item in (direct, derived) if item is not None]
    return max(candidates, key=lambda item: item.period_end) if candidates else None


def _all_periods(
    facts: dict[str, Any], concepts: Sequence[str], cutoff: date | datetime
) -> dict[date, tuple[Decimal, date]]:
    merged: dict[date, tuple[Decimal, date]] = {}
    for concept in concepts:
        for period_end, value, filed in _annual_entries(facts, concept, "USD", cutoff):
            merged.setdefault(period_end, (value, filed))
    return merged
