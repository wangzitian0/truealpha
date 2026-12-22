"""SEC company-facts financial-fact source adapter (ADR A1 / #171)."""

from __future__ import annotations

import json
from bisect import bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

import psycopg
from factors.snapshot_inputs import OperatingBranch
from truealpha_contracts.common import canonical_sha256
from truealpha_contracts.models import DataSource
from truealpha_contracts.strategy import load_live_strategy_definition

from data_engine.contracts.concept_mapping import ConceptMappingRuleset, ConceptRef, ResolutionKind
from data_engine.contracts.datahub import CaptureWorkItem
from data_engine.contracts.obligation_reason_codes import ObligationReasonCode
from data_engine.datahub.capture_core.concept_mapping import DEFAULT_RULESET
from data_engine.datahub.capture_core.corroboration_audit import FETCH, record_lost_corroboration
from data_engine.datahub.capture_core.executor import (
    Corroboration,
    FetchFailure,
    FetchOutcome,
    FetchSuccess,
    NormalizedRecord,
    RawResponse,
    build_corroboration,
)
from data_engine.datahub.capture_core.issuer_registry import (
    ANNUAL_STATEMENT_FORMS,
    INTERIM_STATEMENT_FORMS,
    STATEMENT_FORMS,
    UNAVAILABLE_PAYLOAD_KEY,
    StatementFiling,
    is_no_gaap_gross_profit_sic,
)
from data_engine.datahub.capture_core.parser_identity import MAPPING_VERSION, PARSER_VERSION
from data_engine.datahub.capture_core.source_registrations import AsOfAxis, knowable_instant
from data_engine.datahub.share_basis import MISSING_CLASS_RATIO
from data_engine.sources.gateway import BudgetExhausted, CapacityExceeded

if TYPE_CHECKING:
    from data_engine.datahub.capture_core.source_registrations import RouteCell, RouteContext
    from data_engine.datahub.standards.listing_unit_ratio import ListingUnitRatio

_ANNUAL_MINIMUM_DAYS = 350
_DOCUMENT_KEY = "_document"
SHARES_POINT_IN_TIME = "point_in_time"
SHARES_WEIGHTED_AVERAGE_BASIC = "weighted_average_basic"

CORROBORATED_FINANCIAL_FIELDS: tuple[str, ...] = (
    "revenue",
    "net_income",
    "gross_profit",
    "total_assets",
    "eps_basic",
    "eps_diluted",
)
_EVIDENCE_TOKENS = ("accession", "form", "filed", "raw")
_DOMESTIC_10K_FORMS = frozenset({"10-K", "10-K/A", "10-KT", "10-KT/A"})
_FOREIGN_ANNUAL_FORMS = frozenset({"20-F", "20-F/A", "40-F", "40-F/A"})

_INVESTMENT_TIERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("short_term_investments+long_term_investments", ("short_term_investments", "long_term_investments")),
    ("marketable_securities", ("marketable_securities_current", "marketable_securities_noncurrent")),
    ("securities", ("afs_debt_securities", "htm_securities", "equity_securities_fvni")),
    ("investments_total", ("investments_total",)),
)
_BANK_PORTFOLIO_TIERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "securities+fed_funds_sold",
        ("afs_debt_securities", "htm_securities", "equity_securities_fvni", "fed_funds_sold"),
    ),
    ("investments_total", ("investments_total",)),
)


@dataclass(frozen=True)
class FinancialFactsBundle:
    """Point-in-time annual figures yielded by one company-facts payload at a cutoff."""

    gross_profit: Decimal | None
    total_assets: Decimal | None
    shares_outstanding: Decimal | None
    revenue: Decimal | None
    pre_provision_profit: Decimal | None
    raw_bytes: bytes
    knowable_at: datetime | None
    operating_period_end: date | None = None
    revenue_period_end: date | None = None
    shares_period_end: date | None = None
    period_start: date | None = None
    net_income: Decimal | None = None
    net_income_by_period: Mapping[date, Decimal] = field(default_factory=dict)
    vintages: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    financial_assets: Decimal | None = None
    financial_assets_basis: str | None = None
    financial_returns: Decimal | None = None
    financial_returns_basis: str | None = None
    financial_returns_is_proxy: bool = False
    shares_basis: str | None = None
    latest_statement_period_end: date | None = None
    latest_annual_period_end: date | None = None
    document: Mapping[str, Any] | None = field(default=None, repr=False, compare=False)
    stockholders_equity: Decimal | None = None
    preferred_stock_value: Decimal | None = None
    goodwill: Decimal | None = None
    intangible_assets_net_excluding_goodwill: Decimal | None = None
    intangible_basis: str | None = None
    tangible_equity_period_end: date | None = None
    bank_net_revenue: Decimal | None = None
    currency: str | None = None
    companyfacts_headcount: Decimal | None = None
    companyfacts_headcount_vintage: Mapping[str, Any] | None = None
    companyfacts_headcount_knowable_at: datetime | None = None


@dataclass(frozen=True)
class FinancialComponents:
    """Financial assets and returns resolved by declared preference."""

    assets: _Datum | None
    assets_basis: str | None
    returns: _Datum | None
    returns_basis: str | None
    returns_is_proxy: bool


@dataclass(frozen=True)
class SecTarget:
    """Resolved fetch coordinates for one financial-fact work item."""

    cik: int
    cutoff: date
    issuer_id: str
    instrument_id: str
    listing_id: str
    operating_branch: OperatingBranch
    predecessor_cik: int | None = None
    predecessor_signed: bool = False
    statement_filings: tuple[StatementFiling, ...] = ()
    registry_unavailable: bool = False
    ticker: str = ""
    sic: str | None = None


FinancialFactsFetcher = Callable[[int, date, OperatingBranch], FinancialFactsBundle | None]


@dataclass(frozen=True)
class FinancialFactAssertion:
    """Annual figures asserted by a corroborating second origin at a cutoff."""

    raw_bytes: bytes
    period_end: date
    values: Mapping[str, Decimal | None]
    by_period_end: Mapping[date, Mapping[str, Decimal | None]]
    knowable_at: datetime
    currency: str | None = None
    accounting_standards: str | None = None


FinancialFactCorroborator = Callable[[str, date], FinancialFactAssertion | None]


@dataclass(frozen=True)
class FinancialFactCorroboratingOrigin:
    """Independent second financial-fact origin with its parser identity."""

    origin: str
    parser_version: str
    mapping_version: str
    fetch: FinancialFactCorroborator
    confidence: Decimal | None = None
    raw_source: DataSource = DataSource.MOOMOO


@dataclass(frozen=True)
class HeadcountFact:
    """Point-in-time employee headcount extracted from filing text (#70)."""

    value: Decimal
    knowable_at: datetime
    source: str | None = None
    evidence_ref: str | None = None
    period_end: date | None = None
    confidence: Decimal | None = None


def headcount_vintage(fact: HeadcountFact) -> dict[str, Any]:
    """Serialize headcount evidence tokens (`accession`, `form`, `filed`, `raw`) as JSON-ready metadata."""
    parsed: dict[str, str | None] = dict.fromkeys(_EVIDENCE_TOKENS)
    for token in (fact.evidence_ref or "").split():
        key, separator, value = token.partition("=")
        if separator and key in parsed and parsed[key] is None:
            parsed[key] = value or None
    return {
        "accession": parsed["accession"],
        "confidence": None if fact.confidence is None else str(fact.confidence),
        "evidence_ref": fact.evidence_ref,
        "filed": parsed["filed"],
        "form": parsed["form"],
        "knowable_at": fact.knowable_at.isoformat(),
        "period_end": None if fact.period_end is None else fact.period_end.isoformat(),
        "raw": parsed["raw"],
        "source": fact.source,
    }


HeadcountExtractor = Callable[[int, date], HeadcountFact | None]
ListingRatioReader = Callable[[int, date, str], "ListingUnitRatio"]

from data_engine.datahub.capture_core.executor import (  # noqa: E402
    SourceUnavailableError as SourceUnavailableError,
)


@dataclass(frozen=True)
class _Datum:
    """One eligible XBRL fact with its filing metadata and fiscal period."""

    value: Decimal
    filed: date
    period_end: date
    period_start: date | None = None
    accession: str | None = None
    form: str | None = None
    fy: int | None = None
    fp: str | None = None
    statement_form: bool | None = None
    document: str | None = None

    @property
    def rank(self) -> int:
        return 1 if self.statement_form is False else 0


def _text_or_none(value: object) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def _statement_form(form: str | None) -> bool | None:
    return None if form is None else form in STATEMENT_FORMS


def _combined_statement_form(datums: Sequence[_Datum]) -> bool | None:
    flags = [datum.statement_form for datum in datums]
    if False in flags:
        return False
    return None if None in flags else True


def _combined_document(datums: Sequence[_Datum]) -> str | None:
    documents = sorted({datum.document for datum in datums if datum.document is not None})
    return "+".join(documents) if documents else None


def _segment_key(entry: Mapping[str, Any], unit: str) -> str | None:
    if unit != "shares":
        return None
    segment = entry.get("segment")
    if segment is None:
        return None
    if isinstance(segment, Mapping):
        return json.dumps(segment, sort_keys=True, separators=(",", ":"))
    return _text_or_none(segment)


def _record_better_datum(values: dict[date, _Datum], end: date, datum: _Datum) -> None:
    existing = values.get(end)
    if existing is None or (datum.rank, -datum.filed.toordinal()) < (existing.rank, -existing.filed.toordinal()):
        values[end] = datum


def _parse_entry_datum(entry: Mapping[str, Any], *, cutoff: date, allow_duration: bool) -> _Datum | None:
    filed_raw, end_raw, start_raw, val = entry.get("filed"), entry.get("end"), entry.get("start"), entry.get("val")
    if filed_raw is None or end_raw is None or val is None:
        return None
    if not allow_duration and start_raw is not None:
        return None
    form = _text_or_none(entry.get("form"))
    try:
        filed, end = date.fromisoformat(filed_raw), date.fromisoformat(end_raw)
        start = date.fromisoformat(start_raw) if start_raw is not None else None
        if start is not None and (form in INTERIM_STATEMENT_FORMS or (end - start).days < _ANNUAL_MINIMUM_DAYS):
            return None
        value = Decimal(str(val))
    except (InvalidOperation, ValueError):
        return None
    if filed > cutoff:
        return None
    fy_raw = entry.get("fy")
    return _Datum(
        value=value,
        filed=filed,
        period_end=end,
        period_start=start,
        accession=_text_or_none(entry.get("accn")),
        form=form,
        fy=int(fy_raw) if isinstance(fy_raw, int) or (isinstance(fy_raw, str) and fy_raw.isdigit()) else None,
        fp=_text_or_none(entry.get("fp")),
        statement_form=_statement_form(form),
        document=_text_or_none(entry.get(_DOCUMENT_KEY)),
    )


def prune_company_facts(payload: Mapping[str, Any], ruleset: ConceptMappingRuleset = DEFAULT_RULESET) -> dict[str, Any]:
    """Keep only concepts referenced by `ruleset` and headcount so large SEC payloads drop unused XBRL trees."""
    allowed: set[tuple[str, str]] = {("dei", "EntityNumberOfEmployees")}
    for mapping in ruleset.mappings:
        for item in mapping.concepts:
            allowed.add((item.taxonomy, item.concept))
    raw_facts = payload.get("facts") or {}
    pruned_facts: dict[str, dict[str, Any]] = {}
    for taxonomy, concept in allowed:
        concepts = raw_facts.get(taxonomy)
        if isinstance(concepts, Mapping) and concept in concepts:
            pruned_facts.setdefault(taxonomy, {})[concept] = concepts[concept]
    slim: dict[str, Any] = {"facts": pruned_facts}
    for meta_key in ("cik", "entityName"):
        if meta_key in payload:
            slim[meta_key] = payload[meta_key]
    return slim


class IndexedFacts(dict[str, Any]):
    """Per-issuer `dict` subclass caching parsed XBRL entries across multiple cutoffs."""

    def __init__(self, payload: Mapping[str, Any]) -> None:
        super().__init__(payload)
        self._entry_cache: dict[tuple[str, str, str, bool, bool], tuple[_Datum, ...]] = {}
        self._snapshot_cache: dict[
            tuple[str, str, str, bool, bool], tuple[tuple[date, ...], tuple[dict[date, _Datum], ...]]
        ] = {}
        self._stmt_ends_cache: dict[str, tuple[tuple[date, ...], tuple[tuple[date | None, date | None], ...]]] = {}
        self._headcount_cache: tuple[tuple[date, ...], tuple[tuple[Decimal, dict[str, Any], datetime], ...]] | None = (
            None
        )
        self._headcount_loaded: bool = False
        self._field_snapshot_cache: dict[tuple[str, str], tuple[tuple[date, ...], tuple[dict[date, _Datum], ...]]] = {}

    def parsed_entries(
        self, taxonomy: str, concept: str, unit: str, *, allow_duration: bool, segmented_only: bool
    ) -> tuple[_Datum, ...]:
        cache_key = (taxonomy, concept, unit, allow_duration, segmented_only)
        cached = self._entry_cache.get(cache_key)
        if cached is not None:
            return cached
        entries = self.get("facts", {}).get(taxonomy, {}).get(concept, {}).get("units", {}).get(unit)
        parsed: list[_Datum] = []
        for entry in entries or ():
            has_segment = _segment_key(entry, unit) is not None
            if has_segment != segmented_only:
                continue
            datum = _parse_entry_datum(entry, cutoff=date.max, allow_duration=allow_duration)
            if datum is not None:
                parsed.append(datum)
        result = tuple(parsed)
        self._entry_cache[cache_key] = result
        return result

    def values_by_period_end(
        self, taxonomy: str, concept: str, unit: str, cutoff: date, *, allow_duration: bool, segmented_only: bool
    ) -> dict[date, _Datum]:
        cache_key = (taxonomy, concept, unit, allow_duration, segmented_only)
        cached = self._snapshot_cache.get(cache_key)
        if cached is None:
            entries = self.parsed_entries(
                taxonomy, concept, unit, allow_duration=allow_duration, segmented_only=segmented_only
            )
            if not entries:
                cached = ((), ())
            else:
                sorted_entries = sorted(entries, key=lambda datum: datum.filed)
                filed_dates: list[date] = []
                snapshots: list[dict[date, _Datum]] = []
                working: dict[date, _Datum] = {}
                idx = 0
                total = len(sorted_entries)
                while idx < total:
                    filed_at = sorted_entries[idx].filed
                    while idx < total and sorted_entries[idx].filed == filed_at:
                        datum = sorted_entries[idx]
                        _record_better_datum(working, datum.period_end, datum)
                        idx += 1
                    filed_dates.append(filed_at)
                    snapshots.append(dict(working))
                cached = (tuple(filed_dates), tuple(snapshots))
            self._snapshot_cache[cache_key] = cached
        filed_dates_t, snapshots_t = cached
        if not filed_dates_t:
            return {}
        pos = bisect_right(filed_dates_t, cutoff) - 1
        return {} if pos < 0 else snapshots_t[pos]

    def statement_period_ends(self, ruleset: ConceptMappingRuleset, cutoff: date) -> tuple[date | None, date | None]:
        cache_key = ruleset.content_sha256
        cached = self._stmt_ends_cache.get(cache_key)
        if cached is None:
            records: list[tuple[date, date, bool]] = []
            for item in _declared_concepts(ruleset, "total_assets"):
                body = self.get("facts", {}).get(item.taxonomy, {}).get(item.concept, {})
                for entries in body.get("units", {}).values():
                    for entry in entries:
                        form, filed_raw, end_raw = entry.get("form"), entry.get("filed"), entry.get("end")
                        if (
                            form not in STATEMENT_FORMS
                            or entry.get("start") is not None
                            or not filed_raw
                            or not end_raw
                        ):
                            continue
                        try:
                            filed, end = date.fromisoformat(filed_raw), date.fromisoformat(end_raw)
                        except ValueError:
                            continue
                        records.append((filed, end, form in ANNUAL_STATEMENT_FORMS))
            if not records:
                cached = ((), ())
            else:
                records.sort(key=lambda rec: rec[0])
                filed_dates: list[date] = []
                ends_prefix: list[tuple[date | None, date | None]] = []
                latest: date | None = None
                latest_annual: date | None = None
                idx = 0
                total = len(records)
                while idx < total:
                    filed_at = records[idx][0]
                    while idx < total and records[idx][0] == filed_at:
                        _, end, is_annual = records[idx]
                        latest = end if latest is None else max(latest, end)
                        if is_annual:
                            latest_annual = end if latest_annual is None else max(latest_annual, end)
                        idx += 1
                    filed_dates.append(filed_at)
                    ends_prefix.append((latest, latest_annual))
                cached = (tuple(filed_dates), tuple(ends_prefix))
            self._stmt_ends_cache[cache_key] = cached
        filed_dates_t, ends_t = cached
        if not filed_dates_t:
            return None, None
        pos = bisect_right(filed_dates_t, cutoff) - 1
        return (None, None) if pos < 0 else ends_t[pos]

    def companyfacts_headcount(self, cutoff: date) -> tuple[Decimal, dict[str, Any], datetime] | None:
        if not self._headcount_loaded:
            units = self.get("facts", {}).get("dei", {}).get("EntityNumberOfEmployees", {}).get("units", {})
            records: list[tuple[date, date, str, str, Decimal]] = []
            if isinstance(units, Mapping):
                for unit_key in ("pure", "employees", "persons", "person"):
                    entries = units.get(unit_key)
                    if not isinstance(entries, Sequence):
                        continue
                    for entry in entries:
                        if not isinstance(entry, Mapping):
                            continue
                        raw_val, raw_end, raw_filed = entry.get("val"), entry.get("end"), entry.get("filed")
                        acc = str(entry.get("accn") or "").strip()
                        form = str(entry.get("form") or "").strip()
                        if raw_val is None or not raw_end or not raw_filed or not acc:
                            continue
                        try:
                            end_dt = date.fromisoformat(str(raw_end)[:10])
                            filed_dt = date.fromisoformat(str(raw_filed)[:10])
                            val_dec = Decimal(str(raw_val))
                        except (TypeError, ValueError):
                            continue
                        if val_dec <= 0 or val_dec != val_dec.to_integral_value():
                            continue
                        records.append((end_dt, filed_dt, acc, form, val_dec))
            if records:
                records.sort(key=lambda cand: cand[1])
                filed_dates: list[date] = []
                prefix: list[tuple[Decimal, dict[str, Any], datetime]] = []
                best: tuple[date, date, str, str, Decimal] | None = None
                idx = 0
                total = len(records)
                while idx < total:
                    filed_at = records[idx][1]
                    while idx < total and records[idx][1] == filed_at:
                        cand = records[idx]
                        if best is None or (cand[0], cand[1]) > (best[0], best[1]):
                            best = cand
                        idx += 1
                    assert best is not None
                    end_dt, best_filed, acc, form, val_dec = best
                    filed_dates.append(filed_at)
                    prefix.append(
                        (
                            val_dec,
                            {
                                "accession": acc,
                                "form": form or "10-K",
                                "filed": best_filed.isoformat(),
                                "period_end": end_dt.isoformat(),
                                "raw": f"companyfacts:dei:EntityNumberOfEmployees={int(val_dec)}",
                            },
                            knowable_instant(AsOfAxis.ACCESSION, best_filed),
                        )
                    )
                self._headcount_cache = (tuple(filed_dates), tuple(prefix))
            else:
                self._headcount_cache = None
            self._headcount_loaded = True
        if self._headcount_cache is None:
            return None
        filed_dates_t, prefix_t = self._headcount_cache
        pos = bisect_right(filed_dates_t, cutoff) - 1
        return None if pos < 0 else prefix_t[pos]

    def resolve_field(self, ruleset: ConceptMappingRuleset, field_name: str, cutoff: date) -> dict[date, _Datum]:
        cache_key = (ruleset.content_sha256, field_name)
        cached = self._field_snapshot_cache.get(cache_key)
        if cached is None:
            mapping = ruleset.mapping_for(field_name)
            if mapping is None:
                cached = ((), ())
            else:
                concepts = tuple((item.taxonomy, item.concept) for item in mapping.concepts)
                filed_dates_set = {
                    datum.filed
                    for taxonomy, concept in concepts
                    for datum in self.parsed_entries(
                        taxonomy, concept, mapping.unit, allow_duration=True, segmented_only=False
                    )
                }
                if not filed_dates_set:
                    cached = ((), ())
                else:
                    sorted_dates = tuple(sorted(filed_dates_set))
                    if mapping.kind is ResolutionKind.FALLBACK:
                        snapshots = tuple(_preferred_variant(self, concepts, mapping.unit, d) for d in sorted_dates)
                    else:
                        snapshots = tuple(_merge_variants(self, concepts, mapping.unit, d) for d in sorted_dates)
                    cached = (sorted_dates, snapshots)
            self._field_snapshot_cache[cache_key] = cached
        filed_dates_t, snapshots_t = cached
        if not filed_dates_t:
            return {}
        pos = bisect_right(filed_dates_t, cutoff) - 1
        return {} if pos < 0 else snapshots_t[pos]


def annual_values_by_period_end(
    facts: dict[str, Any], taxonomy: str, concept: str, unit: str, cutoff: date
) -> dict[date, _Datum]:
    """Annual or instant values of one XBRL concept knowable at `cutoff`, keyed by period end."""
    if isinstance(facts, IndexedFacts):
        return facts.values_by_period_end(taxonomy, concept, unit, cutoff, allow_duration=True, segmented_only=False)
    entries = facts.get("facts", {}).get(taxonomy, {}).get(concept, {}).get("units", {}).get(unit)
    if not entries:
        return {}
    values: dict[date, _Datum] = {}
    for entry in entries:
        if _segment_key(entry, unit) is not None:
            continue
        parsed = _parse_entry_datum(entry, cutoff=cutoff, allow_duration=True)
        if parsed is not None:
            _record_better_datum(values, parsed.period_end, parsed)
    return values


def _latest(values: dict[date, _Datum]) -> _Datum | None:
    return values[max(values)] if values else None


def _best_candidate(*candidates: _Datum | None) -> _Datum | None:
    present = [datum for datum in candidates if datum is not None]
    return max(present, key=lambda datum: (datum.period_end, -datum.rank)) if present else None


def _merge_variants(
    facts: dict[str, Any], concepts: Sequence[tuple[str, str]], unit: str, cutoff: date
) -> dict[date, _Datum]:
    merged: dict[date, _Datum] = {}
    for taxonomy, concept in concepts:
        for end, datum in annual_values_by_period_end(facts, taxonomy, concept, unit, cutoff).items():
            existing = merged.get(end)
            if existing is None or datum.rank < existing.rank:
                merged[end] = datum
    return merged


def _preferred_variant(
    facts: dict[str, Any], concepts: Sequence[tuple[str, str]], unit: str, cutoff: date
) -> dict[date, _Datum]:
    series = [annual_values_by_period_end(facts, taxonomy, concept, unit, cutoff) for taxonomy, concept in concepts]
    for values in series:
        if any(datum.rank == 0 for datum in values.values()):
            return values
    return next((values for values in series if values), {})


def _difference_at_shared_period(base: dict[date, _Datum], subtracted: dict[date, _Datum]) -> _Datum | None:
    shared = set(base) & set(subtracted)
    if not shared:
        return None
    end = max(shared)
    later = base[end] if base[end].filed >= subtracted[end].filed else subtracted[end]
    return _Datum(
        value=base[end].value - subtracted[end].value,
        filed=later.filed,
        period_end=end,
        period_start=base[end].period_start or subtracted[end].period_start,
        accession=later.accession,
        form=later.form,
        fy=later.fy,
        fp=later.fp,
        statement_form=_combined_statement_form((base[end], subtracted[end])),
        document=_combined_document((base[end], subtracted[end])),
    )


def resolve_field(
    facts: dict[str, Any], ruleset: ConceptMappingRuleset, field_name: str, cutoff: date
) -> dict[date, _Datum]:
    """Resolve the annual series for one declared field by its `ResolutionKind`."""
    if isinstance(facts, IndexedFacts):
        return facts.resolve_field(ruleset, field_name, cutoff)
    mapping = ruleset.mapping_for(field_name)
    if mapping is None:
        return {}
    concepts = tuple((item.taxonomy, item.concept) for item in mapping.concepts)
    if mapping.kind is ResolutionKind.FALLBACK:
        return _preferred_variant(facts, concepts, mapping.unit, cutoff)
    return _merge_variants(facts, concepts, mapping.unit, cutoff)


def _field_series_memo(
    facts: dict[str, Any], ruleset: ConceptMappingRuleset, cutoff: date
) -> Callable[[str], dict[date, _Datum]]:
    memo: dict[str, dict[date, _Datum]] = {}

    def series(field_name: str) -> dict[date, _Datum]:
        if field_name not in memo:
            memo[field_name] = resolve_field(facts, ruleset, field_name, cutoff)
        return memo[field_name]

    return series


def _combined_cogs_and_services(facts: dict[str, Any], cutoff: date) -> dict[date, _Datum]:
    cogs = annual_values_by_period_end(facts, "us-gaap", "CostOfGoodsSold", "USD", cutoff)
    cos = annual_values_by_period_end(facts, "us-gaap", "CostOfServices", "USD", cutoff)
    combined_tags = set(annual_values_by_period_end(facts, "us-gaap", "CostOfRevenue", "USD", cutoff)) | set(
        annual_values_by_period_end(facts, "us-gaap", "CostOfGoodsAndServicesSold", "USD", cutoff)
    )
    combined: dict[date, _Datum] = {}
    for end in (set(cogs) & set(cos)) - combined_tags:
        combined[end] = _sum_at(end, [cogs[end], cos[end]])
    return combined


def _companyfacts_headcount(facts: dict[str, Any], cutoff: date) -> tuple[Decimal, dict[str, Any], datetime] | None:
    if isinstance(facts, IndexedFacts):
        return facts.companyfacts_headcount(cutoff)
    units = facts.get("facts", {}).get("dei", {}).get("EntityNumberOfEmployees", {}).get("units", {})
    if not isinstance(units, Mapping):
        return None
    best: tuple[date, date, str, str, Decimal] | None = None
    for unit_key in ("pure", "employees", "persons", "person"):
        entries = units.get(unit_key)
        if not isinstance(entries, Sequence):
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            raw_val, raw_end, raw_filed = entry.get("val"), entry.get("end"), entry.get("filed")
            acc = str(entry.get("accn") or "").strip()
            form = str(entry.get("form") or "").strip()
            if raw_val is None or not raw_end or not raw_filed or not acc:
                continue
            try:
                end_dt = date.fromisoformat(str(raw_end)[:10])
                filed_dt = date.fromisoformat(str(raw_filed)[:10])
                val_dec = Decimal(str(raw_val))
            except (TypeError, ValueError):
                continue
            if filed_dt > cutoff or val_dec <= 0 or val_dec != val_dec.to_integral_value():
                continue
            cand = (end_dt, filed_dt, acc, form, val_dec)
            if best is None or (cand[0], cand[1]) > (best[0], best[1]):
                best = cand
    if best is None:
        return None
    end_dt, filed_dt, acc, form, val_dec = best
    knowable = knowable_instant(AsOfAxis.ACCESSION, filed_dt)
    vintage = {
        "accession": acc,
        "form": form or "10-K",
        "filed": filed_dt.isoformat(),
        "period_end": end_dt.isoformat(),
        "raw": f"companyfacts:dei:EntityNumberOfEmployees={int(val_dec)}",
    }
    return val_dec, vintage, knowable


_TOTAL_INSURANCE_EXPENSE_CONCEPTS = frozenset({"BenefitsLossesAndExpenses"})


def _pure_insurance_claims_concepts(ruleset: ConceptMappingRuleset) -> tuple[tuple[str, str], ...]:
    return tuple(
        (item.taxonomy, item.concept)
        for item in _declared_concepts(ruleset, "insurance_claims")
        if item.concept not in _TOTAL_INSURANCE_EXPENSE_CONCEPTS
    )


def gross_profit(
    facts: dict[str, Any], cutoff: date, ruleset: ConceptMappingRuleset = DEFAULT_RULESET
) -> _Datum | None:
    """Reported `GrossProfit` or `revenue - cost_of_revenue`, aligned to latest revenue period."""
    direct = _latest(resolve_field(facts, ruleset, "gross_profit", cutoff))
    revenue = resolve_field(facts, ruleset, "revenue", cutoff)
    derived = _difference_at_shared_period(
        revenue,
        resolve_field(facts, ruleset, "cost_of_revenue", cutoff),
    )
    hybrid = _difference_at_shared_period(revenue, _combined_cogs_and_services(facts, cutoff))
    candidates: list[_Datum | None] = [direct, hybrid, derived]
    if revenue:
        latest_rev = max(revenue)
        candidates = [c for c in candidates if c is not None and c.period_end == latest_rev]
    return _best_candidate(*candidates)


def _declared_concepts(ruleset: ConceptMappingRuleset, field_name: str) -> tuple[ConceptRef, ...]:
    mapping = ruleset.mapping_for(field_name)
    return () if mapping is None else mapping.concepts


def insurance_pre_claims_profit(
    facts: dict[str, Any], cutoff: date, ruleset: ConceptMappingRuleset = DEFAULT_RULESET
) -> _Datum | None:
    """Insurance operating numerator aligned to latest revenue: direct `GrossProfit`, else `revenue - claims (- cost_of_revenue)`."""
    revenue = resolve_field(facts, ruleset, "revenue", cutoff)
    if not revenue:
        return None
    latest_end = max(revenue)
    direct = resolve_field(facts, ruleset, "gross_profit", cutoff).get(latest_end)
    if direct is not None:
        return direct
    pure_concepts = _pure_insurance_claims_concepts(ruleset)
    pure_claims = _preferred_variant(facts, pure_concepts, "USD", cutoff) if pure_concepts else {}
    if latest_end in pure_claims:
        cogs = resolve_field(facts, ruleset, "cost_of_revenue", cutoff)
        combined_cogs = _combined_cogs_and_services(facts, cutoff)
        cost_datum = _best_candidate(combined_cogs.get(latest_end), cogs.get(latest_end))
        subtracted = (
            _sum_at(latest_end, [pure_claims[latest_end], cost_datum])
            if cost_datum is not None
            else pure_claims[latest_end]
        )
        return _difference_at_shared_period({latest_end: revenue[latest_end]}, {latest_end: subtracted})
    claims = resolve_field(facts, ruleset, "insurance_claims", cutoff)
    datum = _difference_at_shared_period(revenue, claims)
    return None if datum is None or datum.period_end != latest_end else datum


def _bank_net_revenue_series(
    facts: dict[str, Any], cutoff: date, ruleset: ConceptMappingRuleset = DEFAULT_RULESET
) -> dict[date, _Datum]:
    """Per-period bank net revenue series: `RevenuesNetOfInterestExpense`, NII + NoninterestIncome, or fallback."""
    direct = resolve_field(facts, ruleset, "bank_net_revenue", cutoff)
    nii = resolve_field(facts, ruleset, "interest_income_expense_net", cutoff)
    nonii = resolve_field(facts, ruleset, "noninterest_income", cutoff)
    derived = {end: _sum_at(end, [nii[end], nonii[end]]) for end in set(nii) & set(nonii)}
    fallback = resolve_field(facts, ruleset, "bank_revenue", cutoff)
    merged: dict[date, _Datum] = {}
    for end in set(direct) | set(derived) | set(fallback):
        best = _best_candidate(direct.get(end), derived.get(end), fallback.get(end))
        if best is not None:
            merged[end] = best
    return merged


def pre_provision_profit(
    facts: dict[str, Any], cutoff: date, ruleset: ConceptMappingRuleset = DEFAULT_RULESET
) -> _Datum | None:
    """Bank pre-provision net revenue: net revenue minus noninterest expense."""
    return _difference_at_shared_period(
        _bank_net_revenue_series(facts, cutoff, ruleset),
        resolve_field(facts, ruleset, "noninterest_expense", cutoff),
    )


def bank_net_revenue(
    facts: dict[str, Any], cutoff: date, ruleset: ConceptMappingRuleset = DEFAULT_RULESET
) -> _Datum | None:
    """Bank net revenue (`RevenuesNetOfInterestExpense` or `InterestIncomeExpenseNet + NoninterestIncome`)."""
    return _latest(_bank_net_revenue_series(facts, cutoff, ruleset))


def _sum_at(end: date, datums: Sequence[_Datum]) -> _Datum:
    later = max(datums, key=lambda datum: datum.filed)
    return _Datum(
        value=sum((datum.value for datum in datums), Decimal(0)),
        filed=later.filed,
        period_end=end,
        accession=later.accession,
        form=later.form,
        fy=later.fy,
        fp=later.fp,
        statement_form=_combined_statement_form(datums),
        document=_combined_document(datums),
    )


def _tier_at(
    series: Callable[[str], dict[date, _Datum]], end: date, fields: Sequence[str]
) -> tuple[list[_Datum], list[str]]:
    datums: list[_Datum] = []
    named: list[str] = []
    for field_name in fields:
        resolved = series(field_name)
        if end in resolved:
            datums.append(resolved[end])
            named.append(field_name)
    return datums, named


def financial_components(
    facts: dict[str, Any], cutoff: date, branch: OperatingBranch, ruleset: ConceptMappingRuleset = DEFAULT_RULESET
) -> FinancialComponents:
    """Resolve `financial_assets` and `financial_returns` by declared tier preference (#528)."""
    series = _field_series_memo(facts, ruleset, cutoff)
    assets: _Datum | None = None
    assets_basis: str | None = None
    if branch is OperatingBranch.FINANCIAL:
        for _basis, fields in _BANK_PORTFOLIO_TIERS:
            ends = {end for field_name in fields for end in series(field_name)}
            if ends:
                end = max(ends)
                datums, named = _tier_at(series, end, fields)
                assets, assets_basis = _sum_at(end, datums), "+".join(named)
                break
        return FinancialComponents(assets, assets_basis, None, None, False)

    cash = _latest(series("cash_and_equivalents"))
    combined = _latest(series("cash_and_short_term_investments"))
    if cash is not None:
        end = cash.period_end
        for _basis, fields in _INVESTMENT_TIERS:
            datums, named = _tier_at(series, end, fields)
            if datums:
                assets, assets_basis = _sum_at(end, [cash, *datums]), "cash_and_equivalents+" + "+".join(named)
                break
        else:
            assets, assets_basis = cash, "cash_and_equivalents"
    elif combined is not None:
        end = combined.period_end
        datums, named = _tier_at(series, end, ("long_term_investments",))
        assets = _sum_at(end, [combined, *datums]) if datums else combined
        assets_basis = "cash_and_short_term_investments" + ("+" + "+".join(named) if named else "")

    returns: _Datum | None = None
    returns_basis: str | None = None
    proxy = False
    income = _latest(series("investment_income"))
    if income is not None:
        parts, named = [income], ["investment_income"]
        for field_name in ("investment_income_dividend", "investment_gains"):
            extra = series(field_name).get(income.period_end)
            if extra is not None:
                parts.append(extra)
                named.append(field_name)
        returns, returns_basis = _sum_at(income.period_end, parts), "+".join(named)
    else:
        nonoperating = _latest(series("nonoperating_income"))
        if nonoperating is not None:
            returns, returns_basis, proxy = nonoperating, "nonoperating_income", True
    return FinancialComponents(assets, assets_basis, returns, returns_basis, proxy)


def _segmented_shares_datum(facts: dict[str, Any], ruleset: ConceptMappingRuleset, cutoff: date) -> _Datum | None:
    """Newest fresh per-class segmented share entry on `shares_outstanding` (#1519)."""
    mapping = ruleset.mapping_for("shares_outstanding")
    if mapping is None:
        return None
    candidates: dict[date, _Datum] = {}
    for item in mapping.concepts:
        if isinstance(facts, IndexedFacts):
            for end, datum in facts.values_by_period_end(
                item.taxonomy, item.concept, mapping.unit, cutoff, allow_duration=False, segmented_only=True
            ).items():
                _record_better_datum(candidates, end, datum)
            continue
        entries = facts.get("facts", {}).get(item.taxonomy, {}).get(item.concept, {}).get("units", {}).get(mapping.unit)
        for entry in entries or ():
            if _segment_key(entry, mapping.unit) is None:
                continue
            parsed = _parse_entry_datum(entry, cutoff=cutoff, allow_duration=False)
            if parsed is not None:
                _record_better_datum(candidates, parsed.period_end, parsed)
    return _fresh_shares(_latest(candidates), cutoff)


def _shares_basis(
    shares_primary: _Datum | None,
    shares_fallback: _Datum | None,
    segmented_shares: _Datum | None = None,
) -> str | None:
    if shares_primary is not None:
        return SHARES_POINT_IN_TIME
    if shares_fallback is not None:
        return SHARES_WEIGHTED_AVERAGE_BASIC
    if segmented_shares is not None:
        return MISSING_CLASS_RATIO
    return None


def _ruleset_currency(ruleset: ConceptMappingRuleset) -> str | None:
    mapping = ruleset.mapping_for("revenue") or ruleset.mapping_for("total_assets")
    return None if mapping is None else mapping.unit


def _detect_non_usd_reporting_currency(
    facts: Mapping[str, Any], ruleset: ConceptMappingRuleset, cutoff: date
) -> str | None:
    """Detect a non-USD ISO reporting currency from revenue/total_assets concepts when USD facts are absent (#1606)."""
    facts_root = facts.get("facts", {})
    if not isinstance(facts_root, Mapping):
        return None
    currencies: set[str] = set()
    for field_name in ("revenue", "total_assets"):
        for item in _declared_concepts(ruleset, field_name):
            units = facts_root.get(item.taxonomy, {}).get(item.concept, {}).get("units", {})
            if not isinstance(units, Mapping):
                continue
            for unit, entries in units.items():
                if not (
                    isinstance(unit, str) and len(unit) == 3 and unit.isalpha() and unit.isupper() and unit != "USD"
                ):
                    continue
                if not isinstance(entries, Sequence):
                    continue
                for entry in entries:
                    if not isinstance(entry, Mapping):
                        continue
                    filed_raw = entry.get("filed")
                    if not isinstance(filed_raw, str):
                        continue
                    try:
                        if date.fromisoformat(filed_raw) <= cutoff:
                            currencies.add(unit)
                            break
                    except ValueError:
                        continue
    return sorted(currencies)[0] if currencies else None


def build_bundle(
    facts: dict[str, Any],
    cutoff: date,
    branch: OperatingBranch,
    *,
    raw_bytes: bytes | None = None,
    ruleset: ConceptMappingRuleset = DEFAULT_RULESET,
) -> FinancialFactsBundle:
    """Extract the PIT financial-fact bundle from a company-facts payload."""
    assets = _latest(resolve_field(facts, ruleset, "total_assets", cutoff))
    raw_shares_primary = _latest(resolve_field(facts, ruleset, "shares_outstanding", cutoff))
    raw_shares_fallback = _latest(resolve_field(facts, ruleset, "shares_outstanding_last_resort", cutoff))
    shares_primary = _fresh_shares(raw_shares_primary, cutoff)
    shares_fallback = _fresh_shares(raw_shares_fallback, cutoff)
    segmented_shares = (
        _segmented_shares_datum(facts, ruleset, cutoff) if shares_primary is None and shares_fallback is None else None
    )
    shares = shares_primary or shares_fallback
    shares_basis = _shares_basis(shares_primary, shares_fallback, segmented_shares)
    shares_period_end = _newest_period_end(shares, segmented_shares, raw_shares_primary, raw_shares_fallback)

    revenue = _latest(resolve_field(facts, ruleset, "revenue", cutoff))
    earnings_periods = resolve_field(facts, ruleset, "net_income", cutoff)
    net_income = _latest(earnings_periods) if earnings_periods else None

    pre_provision: _Datum | None = None
    bank_net_rev: _Datum | None = None
    insurer_profit: _Datum | None = None
    gp_datum: _Datum | None = None
    if branch is OperatingBranch.FINANCIAL:
        pre_provision = pre_provision_profit(facts, cutoff, ruleset)
        bank_net_rev = bank_net_revenue(facts, cutoff, ruleset)
        profit = pre_provision
    elif branch is OperatingBranch.INSURANCE:
        insurer_profit = insurance_pre_claims_profit(facts, cutoff, ruleset)
        profit = insurer_profit
        gp_datum = insurer_profit
    else:
        gp_datum = gross_profit(facts, cutoff, ruleset)
        profit = gp_datum

    financial = financial_components(facts, cutoff, branch, ruleset)
    tangible = tangible_common_equity_components(facts, cutoff, branch, ruleset)
    resolved = [
        datum
        for datum in (
            profit,
            bank_net_rev,
            assets,
            shares,
            revenue,
            financial.assets,
            financial.returns,
            tangible.stockholders_equity,
            tangible.preferred_stock_value,
            tangible.goodwill,
            tangible.intangible_assets,
            *earnings_periods.values(),
        )
        if datum is not None
    ]
    knowable = max((datum.filed for datum in resolved), default=None)
    vintages: dict[str, Any] = {
        name: _vintage(datum)
        for name, datum in (
            ("gross_profit", gp_datum),
            ("pre_provision_profit", pre_provision),
            ("bank_net_revenue", bank_net_rev),
            ("insurance_pre_claims_profit", insurer_profit),
            ("total_assets", assets),
            ("shares_outstanding", shares),
            ("shares_weighted_average_basic", shares_fallback if shares_primary is None else None),
            ("revenue", revenue),
            ("net_income", net_income),
            ("financial_assets", financial.assets),
            ("financial_returns", financial.returns),
            ("stockholders_equity", tangible.stockholders_equity),
            ("preferred_stock_value", tangible.preferred_stock_value),
            ("goodwill", tangible.goodwill),
            ("intangible_assets_net_excluding_goodwill", tangible.intangible_assets),
        )
        if datum is not None
    }
    if earnings_periods:
        vintages["net_income_periods"] = {
            end.isoformat(): _vintage(datum) for end, datum in sorted(earnings_periods.items())
        }
    latest_statement, latest_annual = _statement_period_ends(facts, ruleset, cutoff)
    period_start = (profit.period_start if profit is not None else None) or (
        revenue.period_start if revenue is not None else None
    )
    detected_currency = (
        _detect_non_usd_reporting_currency(facts, ruleset, cutoff)
        if revenue is None and assets is None and profit is None
        else None
    )
    cf_headcount = _companyfacts_headcount(facts, cutoff)
    return FinancialFactsBundle(
        gross_profit=_v(gp_datum),
        total_assets=_v(assets),
        shares_outstanding=_v(shares),
        revenue=_v(revenue),
        pre_provision_profit=_v(pre_provision),
        raw_bytes=(
            raw_bytes if raw_bytes is not None else json.dumps(facts, sort_keys=True, separators=(",", ":")).encode()
        ),
        knowable_at=None if knowable is None else knowable_instant(AsOfAxis.ACCESSION, knowable),
        operating_period_end=None if profit is None else profit.period_end,
        revenue_period_end=None if revenue is None else revenue.period_end,
        shares_period_end=shares_period_end,
        period_start=period_start,
        net_income=_v(net_income),
        net_income_by_period={end: datum.value for end, datum in sorted(earnings_periods.items())},
        vintages=vintages,
        financial_assets=_v(financial.assets),
        financial_assets_basis=financial.assets_basis,
        financial_returns=_v(financial.returns),
        financial_returns_basis=financial.returns_basis,
        financial_returns_is_proxy=financial.returns_is_proxy,
        shares_basis=shares_basis,
        latest_statement_period_end=latest_statement,
        latest_annual_period_end=latest_annual,
        document=facts,
        stockholders_equity=_v(tangible.stockholders_equity),
        preferred_stock_value=_v(tangible.preferred_stock_value),
        goodwill=_v(tangible.goodwill),
        intangible_assets_net_excluding_goodwill=_v(tangible.intangible_assets),
        intangible_basis=tangible.intangible_basis,
        tangible_equity_period_end=tangible.period_end,
        bank_net_revenue=_v(bank_net_rev),
        currency=detected_currency or _ruleset_currency(ruleset),
        companyfacts_headcount=None if cf_headcount is None else cf_headcount[0],
        companyfacts_headcount_vintage=None if cf_headcount is None else cf_headcount[1],
        companyfacts_headcount_knowable_at=None if cf_headcount is None else cf_headcount[2],
    )


def _statement_period_ends(
    facts: Mapping[str, Any], ruleset: ConceptMappingRuleset, cutoff: date
) -> tuple[date | None, date | None]:
    """Newest balance-sheet date filed in any periodic statement and in an annual statement."""
    if isinstance(facts, IndexedFacts):
        return facts.statement_period_ends(ruleset, cutoff)
    latest: date | None = None
    latest_annual: date | None = None
    for item in _declared_concepts(ruleset, "total_assets"):
        body = facts.get("facts", {}).get(item.taxonomy, {}).get(item.concept, {})
        for entries in body.get("units", {}).values():
            for entry in entries:
                form, filed_raw, end_raw = entry.get("form"), entry.get("filed"), entry.get("end")
                if form not in STATEMENT_FORMS or entry.get("start") is not None or not filed_raw or not end_raw:
                    continue
                try:
                    filed, end = date.fromisoformat(filed_raw), date.fromisoformat(end_raw)
                except ValueError:
                    continue
                if filed > cutoff:
                    continue
                latest = end if latest is None else max(latest, end)
                if form in ANNUAL_STATEMENT_FORMS:
                    latest_annual = end if latest_annual is None else max(latest_annual, end)
    return latest, latest_annual


def company_facts_record_id(cik: int) -> str:
    return f"companyfacts:CIK{cik:010d}"


def merge_company_facts(
    documents: Sequence[tuple[str, Mapping[str, Any]]], ruleset: ConceptMappingRuleset
) -> dict[str, Any]:
    """Pool declared concepts across an issuer's company-facts documents under multiple CIKs."""
    declared = {(item.taxonomy, item.concept) for mapping in ruleset.mappings for item in mapping.concepts}
    merged: dict[str, Any] = {"facts": {}}
    for record_id, document in documents:
        for taxonomy, concept in sorted(declared):
            body = document.get("facts", {}).get(taxonomy, {}).get(concept)
            if not body:
                continue
            units = merged["facts"].setdefault(taxonomy, {}).setdefault(concept, {"units": {}})["units"]
            for unit, entries in body.get("units", {}).items():
                units.setdefault(unit, []).extend({**entry, _DOCUMENT_KEY: record_id} for entry in entries)
    return merged


@dataclass(frozen=True)
class TangibleCommonEquityComponents:
    """Balance-sheet facts required for banking tangible common equity (#1176)."""

    stockholders_equity: _Datum | None = None
    preferred_stock_value: _Datum | None = None
    goodwill: _Datum | None = None
    intangible_assets: _Datum | None = None
    intangible_basis: str | None = None
    period_end: date | None = None


_INTANGIBLE_SERIES_KEYS = (
    "intangible_assets_net_excluding_goodwill",
    "finite_lived_intangibles_net",
    "indefinite_lived_intangibles",
    "core_deposit_intangibles",
    "goodwill_and_intangible_assets_net",
)
_TCE_SHARED_LOOKBACK_DAYS = 400


def _intangibles_at(
    series: Callable[[str], dict[date, _Datum]],
    end: date,
    goodwill_datum: _Datum | None = None,
) -> tuple[_Datum | None, str | None]:
    total = series("intangible_assets_net_excluding_goodwill").get(end)
    if total is not None:
        return total, "IntangibleAssetsNetExcludingGoodwill"
    finite = series("finite_lived_intangibles_net").get(end)
    indefinite = series("indefinite_lived_intangibles").get(end)
    if finite is not None and indefinite is not None:
        return (
            _sum_at(end, [finite, indefinite]),
            "FiniteLivedIntangibleAssetsNet+IndefiniteLivedIntangibleAssetsExcludingGoodwill",
        )
    if finite is not None:
        return finite, "FiniteLivedIntangibleAssetsNet"
    if indefinite is not None:
        return indefinite, "IndefiniteLivedIntangibleAssetsExcludingGoodwill"
    core_deposit = series("core_deposit_intangibles").get(end)
    if core_deposit is not None:
        return core_deposit, "CoreDepositIntangibleAssetsNet"
    combined = series("goodwill_and_intangible_assets_net").get(end)
    if combined is not None and goodwill_datum is not None and combined.value >= goodwill_datum.value:
        later = combined if combined.filed >= goodwill_datum.filed else goodwill_datum
        return (
            _Datum(
                value=combined.value - goodwill_datum.value,
                filed=later.filed,
                period_end=end,
                accession=later.accession,
                form=later.form,
                fy=later.fy,
                fp=later.fp,
                statement_form=combined.statement_form,
                document=combined.document,
            ),
            "GoodwillAndIntangibleAssetsNet-Goodwill",
        )
    return None, None


def _zero_datum(anchor: _Datum, period_end: date) -> _Datum:
    return _Datum(
        value=Decimal(0),
        filed=anchor.filed,
        period_end=period_end,
        accession=anchor.accession,
        form=anchor.form,
        fy=anchor.fy,
        fp=anchor.fp,
        statement_form=anchor.statement_form,
        document=anchor.document,
    )


def tangible_common_equity_components(
    facts: dict[str, Any], cutoff: date, branch: OperatingBranch, ruleset: ConceptMappingRuleset = DEFAULT_RULESET
) -> TangibleCommonEquityComponents:
    """Resolve banking tangible-common-equity components aligned to shared equity/goodwill/intangibles dates."""
    if branch is not OperatingBranch.FINANCIAL:
        return TangibleCommonEquityComponents()
    series = _field_series_memo(facts, ruleset, cutoff)
    equity = series("stockholders_equity")
    if not equity:
        return TangibleCommonEquityComponents()
    goodwill = series("goodwill")
    latest_equity = max(equity)
    has_any_intangibles = any(series(k) for k in _INTANGIBLE_SERIES_KEYS)
    if not goodwill:
        equity_dates = [
            d for d in sorted(equity, reverse=True) if (latest_equity - d).days <= _TCE_SHARED_LOOKBACK_DAYS
        ]
        for d in equity_dates:
            zero_gw = _zero_datum(equity[d], d)
            intangibles, basis = _intangibles_at(series, d, zero_gw)
            if intangibles is not None:
                return TangibleCommonEquityComponents(
                    stockholders_equity=equity[d],
                    preferred_stock_value=series("preferred_stock_value").get(d),
                    goodwill=zero_gw,
                    intangible_assets=intangibles,
                    intangible_basis=basis,
                    period_end=d,
                )
        if not has_any_intangibles:
            zero = _zero_datum(equity[latest_equity], latest_equity)
            return TangibleCommonEquityComponents(
                stockholders_equity=equity[latest_equity],
                preferred_stock_value=series("preferred_stock_value").get(latest_equity),
                goodwill=zero,
                intangible_assets=zero,
                intangible_basis="equity_no_goodwill_no_separate_intangibles",
                period_end=latest_equity,
            )
        return TangibleCommonEquityComponents(
            stockholders_equity=equity[latest_equity],
            preferred_stock_value=series("preferred_stock_value").get(latest_equity),
        )
    shared_dates = [
        d
        for d in sorted((set(equity) & set(goodwill)), reverse=True)
        if (latest_equity - d).days <= _TCE_SHARED_LOOKBACK_DAYS
    ]
    for d in shared_dates:
        intangibles, basis = _intangibles_at(series, d, goodwill[d])
        if intangibles is not None:
            return TangibleCommonEquityComponents(
                stockholders_equity=equity[d],
                preferred_stock_value=series("preferred_stock_value").get(d),
                goodwill=goodwill[d],
                intangible_assets=intangibles,
                intangible_basis=basis,
                period_end=d,
            )
    if not has_any_intangibles and latest_equity in goodwill:
        gw = goodwill[latest_equity]
        return TangibleCommonEquityComponents(
            stockholders_equity=equity[latest_equity],
            preferred_stock_value=series("preferred_stock_value").get(latest_equity),
            goodwill=gw,
            intangible_assets=_zero_datum(gw, latest_equity),
            intangible_basis="equity_minus_goodwill_no_separate_intangibles",
            period_end=latest_equity,
        )
    return TangibleCommonEquityComponents(
        stockholders_equity=equity[latest_equity],
        preferred_stock_value=series("preferred_stock_value").get(latest_equity),
        goodwill=goodwill.get(latest_equity),
    )


def _vintage(datum: _Datum) -> dict[str, Any]:
    return {
        "accession": datum.accession,
        "document": datum.document,
        "filed": datum.filed.isoformat(),
        "form": datum.form,
        "fp": datum.fp,
        "fy": datum.fy,
        "period_end": datum.period_end.isoformat(),
        "statement_form": datum.statement_form,
    }


def _v(datum: _Datum | None) -> Decimal | None:
    return None if datum is None else datum.value


def _asserts_income(bundle: FinancialFactsBundle) -> bool:
    return any(value is not None for value in (bundle.revenue, bundle.gross_profit, bundle.pre_provision_profit))


def _payload_vintage(
    bundle: FinancialFactsBundle,
    gross_profit_value: Decimal | None,
    headcount_evidence: dict[str, Any] | None,
    bank_net_revenue_value: Decimal | None = None,
) -> dict[str, Any]:
    vintage = {
        key: bundle.vintages[key]
        for key in sorted(bundle.vintages)
        if not (key == "gross_profit" and gross_profit_value is None)
        and not (key == "bank_net_revenue" and bank_net_revenue_value is None)
    }
    if headcount_evidence is not None:
        vintage["headcount"] = headcount_evidence
    return {key: vintage[key] for key in sorted(vintage)}


_FAILOVER_REVENUE_TOLERANCE = Decimal("0.05")


def _finite_decimal_or_none(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return dec if dec.is_finite() else None


def _failover_gross_profit_from_corroborations(
    target: SecTarget,
    bundle: FinancialFactsBundle,
    corroborations: Sequence[Corroboration],
    *,
    expected_currency: str | None = None,
) -> tuple[Decimal, str] | None:
    """Resolve current-period GP from a revenue-matched corroboration when SEC omits GAAP GP (#2012)."""
    if (
        target.operating_branch is not OperatingBranch.NON_FINANCIAL
        or target.registry_unavailable
        or not target.sic
        or is_no_gaap_gross_profit_sic(target.sic)
        or bundle.revenue is None
        or bundle.revenue <= 0
        or bundle.revenue_period_end is None
    ):
        return None
    period_str = bundle.revenue_period_end.isoformat()
    for corr in corroborations:
        if corr.transaction_time.date() > target.cutoff:
            continue
        payload = corr.record.payload
        corr_currency = payload.get("currency")
        if expected_currency is not None and corr_currency != expected_currency:
            continue
        by_period = payload.get("by_period_end")
        period_values = by_period.get(period_str) if isinstance(by_period, Mapping) else None
        if not isinstance(period_values, Mapping):
            if payload.get("period_end") != period_str:
                continue
            period_values = payload
        mm_rev = _finite_decimal_or_none(period_values.get("revenue"))
        mm_gp = _finite_decimal_or_none(period_values.get("gross_profit"))
        if mm_rev is None or mm_rev <= 0 or mm_gp is None:
            continue
        if abs(mm_rev - bundle.revenue) / abs(bundle.revenue) > _FAILOVER_REVENUE_TOLERANCE:
            continue
        if not Decimal("0") < mm_gp <= min(bundle.revenue, mm_rev):
            continue
        return mm_gp, corr.origin
    return None


class SecFinancialFactAdapter:
    """`SourceFetchPort` for `financial-fact`, backed by an injected company-facts fetcher."""

    def __init__(
        self,
        targets: dict[str, SecTarget],
        fetcher: FinancialFactsFetcher,
        *,
        headcount_extractor: HeadcountExtractor | None = None,
        mapping_version: str = MAPPING_VERSION,
        corroborating_origins: Sequence[FinancialFactCorroboratingOrigin] = (),
        ruleset: ConceptMappingRuleset = DEFAULT_RULESET,
        listing_ratio_reader: ListingRatioReader | None = None,
    ) -> None:
        self._targets = targets
        self._fetcher = fetcher
        self._headcount_extractor = headcount_extractor
        self._listing_ratio_reader = listing_ratio_reader
        self._mapping_version = mapping_version
        self._corroborating_origins = tuple(corroborating_origins)
        self._ruleset = ruleset

    def close(self) -> None:
        close_fn = getattr(self._listing_ratio_reader, "close", None)
        if callable(close_fn):
            close_fn()

    def _corroborate(self, target: SecTarget) -> tuple[Corroboration, ...]:
        if not target.ticker:
            return ()
        found: list[Corroboration] = []
        for origin in self._corroborating_origins:
            try:
                assertion = origin.fetch(target.ticker, target.cutoff)
            except Exception as error:  # noqa: BLE001
                record_lost_corroboration(origin.origin, FETCH, target.ticker, error)
                continue
            if assertion is None or assertion.knowable_at.date() > target.cutoff:
                continue
            payload: dict[str, Any] = {
                "issuer_id": target.issuer_id,
                "instrument_id": target.instrument_id,
                "listing_id": target.listing_id,
                "currency": assertion.currency,
                "origin": origin.origin,
                "period_end": assertion.period_end.isoformat(),
                "accounting_standards": assertion.accounting_standards,
                "by_period_end": {
                    end.isoformat(): {name: _s(values.get(name)) for name in CORROBORATED_FINANCIAL_FIELDS}
                    for end, values in sorted(assertion.by_period_end.items())
                },
            }
            for name in CORROBORATED_FINANCIAL_FIELDS:
                payload[name] = _s(assertion.values.get(name))
            found.append(
                build_corroboration(
                    origin=origin.origin,
                    parser_version=origin.parser_version,
                    mapping_version=origin.mapping_version,
                    payload=payload,
                    transaction_time=assertion.knowable_at,
                    confidence=origin.confidence,
                    raw_bytes=assertion.raw_bytes,
                    raw_source=origin.raw_source,
                    record_id=f"{origin.origin}:{target.ticker}:{assertion.period_end.isoformat()}",
                )
            )
        return tuple(found)

    def _resolve_bundle_with_predecessor(self, target: SecTarget) -> FinancialFactsBundle | FetchFailure | None:
        try:
            bundle = self._fetcher(target.cik, target.cutoff, target.operating_branch)
            if bundle is not None and target.predecessor_cik is not None and not _asserts_income(bundle):
                fallback = self._fetcher(target.predecessor_cik, target.cutoff, target.operating_branch)
                if fallback is not None and _asserts_income(fallback):
                    if target.predecessor_signed and bundle.document is not None and fallback.document is not None:
                        merged = merge_company_facts(
                            [
                                (company_facts_record_id(target.cik), bundle.document),
                                (company_facts_record_id(target.predecessor_cik), fallback.document),
                            ],
                            self._ruleset,
                        )
                        return build_bundle(
                            merged,
                            target.cutoff,
                            target.operating_branch,
                            raw_bytes=bundle.raw_bytes,
                            ruleset=self._ruleset,
                        )
                    return fallback
            return bundle
        except (BudgetExhausted, CapacityExceeded):
            return FetchFailure(ObligationReasonCode.DEFERRED_CAPACITY)
        except SourceUnavailableError:
            return FetchFailure(ObligationReasonCode.TRANSIENT_NETWORK)
        except TimeoutError:
            return FetchFailure(ObligationReasonCode.TIMEOUT)

    def _resolve_payload(
        self, target: SecTarget
    ) -> tuple[dict[str, Any], datetime, FinancialFactsBundle] | FetchFailure:
        bundle = self._resolve_bundle_with_predecessor(target)
        if isinstance(bundle, FetchFailure):
            return bundle
        if bundle is None:
            return FetchFailure(ObligationReasonCode.FIELD_UNAVAILABLE)
        if bundle.knowable_at is not None and bundle.knowable_at.date() > target.cutoff:
            return FetchFailure(ObligationReasonCode.LOOK_AHEAD_VIOLATION)

        reference_period_end = bundle.revenue_period_end
        if target.operating_branch is OperatingBranch.FINANCIAL:
            bnr_end_raw = (bundle.vintages.get("bank_net_revenue") or {}).get("period_end")
            if isinstance(bnr_end_raw, str) and bnr_end_raw:
                try:
                    reference_period_end = date.fromisoformat(bnr_end_raw)
                except ValueError:
                    pass
        operating_period_stale = _periods_differ(bundle.operating_period_end, reference_period_end)
        withheld = operating_period_stale or target.registry_unavailable
        gross_profit_value = None if withheld else bundle.gross_profit
        pre_provision_value = None if withheld else bundle.pre_provision_profit
        bank_net_revenue_value = None if withheld else bundle.bank_net_revenue

        knowable_at = bundle.knowable_at or knowable_instant(AsOfAxis.ACCESSION, target.cutoff)
        headcount, headcount_evidence, knowable_at = self._resolve_headcount_fact(target, knowable_at)
        if (
            headcount is None
            and bundle.companyfacts_headcount is not None
            and bundle.companyfacts_headcount_knowable_at is not None
            and bundle.companyfacts_headcount_knowable_at.date() <= target.cutoff
        ):
            headcount = bundle.companyfacts_headcount
            headcount_evidence = dict(bundle.companyfacts_headcount_vintage or {})
            knowable_at = max(knowable_at, bundle.companyfacts_headcount_knowable_at)
        payload: dict[str, Any] = {
            "issuer_id": target.issuer_id,
            "instrument_id": target.instrument_id,
            "listing_id": target.listing_id,
            "operating_branch": target.operating_branch.value,
            "currency": bundle.currency if bundle.currency is not None else _ruleset_currency(self._ruleset),
            "gross_profit": _s(gross_profit_value),
            "total_assets": _s(bundle.total_assets),
            "headcount": _s(headcount),
            "revenue": _s(bundle.revenue),
            "shares_outstanding": _s(bundle.shares_outstanding),
            "shares_basis": bundle.shares_basis,
            "pre_provision_profit": _s(pre_provision_value),
            "operating_period_end": None if withheld else _d(bundle.operating_period_end),
            "revenue_period_end": _d(bundle.revenue_period_end),
            "shares_period_end": _d(bundle.shares_period_end),
            "net_income": _s(bundle.net_income),
            "financial_assets": _s(bundle.financial_assets),
            "financial_returns": _s(bundle.financial_returns),
            "financial_basis": {
                "assets": bundle.financial_assets_basis,
                "returns": bundle.financial_returns_basis,
                "returns_is_proxy": bundle.financial_returns_is_proxy,
            },
            "net_income_by_period": {
                end.isoformat(): _s(value) for end, value in sorted(bundle.net_income_by_period.items())
            },
            "vintage": _payload_vintage(bundle, gross_profit_value, headcount_evidence, bank_net_revenue_value),
        }
        if target.operating_branch is OperatingBranch.FINANCIAL:
            payload.update(
                {
                    "bank_net_revenue": _s(bank_net_revenue_value),
                    "stockholders_equity": _s(bundle.stockholders_equity),
                    "preferred_stock_value": _s(bundle.preferred_stock_value),
                    "goodwill": _s(bundle.goodwill),
                    "intangible_assets_net_excluding_goodwill": _s(bundle.intangible_assets_net_excluding_goodwill),
                    "intangible_basis": bundle.intangible_basis,
                    "tangible_equity_period_end": _d(bundle.tangible_equity_period_end),
                }
            )
        if target.registry_unavailable:
            payload[UNAVAILABLE_PAYLOAD_KEY] = True
        payload.update(self._listing_ratio_fields(target, bundle))
        if operating_period_stale:
            payload["operating_period_stale"] = True
            payload["stale_operating_period_end"] = _d(bundle.operating_period_end)
        return payload, knowable_at, bundle

    def fetch_payload(self, target: SecTarget) -> tuple[dict[str, Any], datetime] | FetchFailure:
        """Resolve normalized financial-fact payload and transaction time without hashing."""
        resolved = self._resolve_payload(target)
        if isinstance(resolved, FetchFailure):
            return resolved
        payload, knowable_at, _bundle = resolved
        return payload, knowable_at

    def fetch(self, work_item: CaptureWorkItem) -> FetchOutcome:
        target = self._targets.get(work_item.work_item_id)
        if target is None:
            return FetchFailure(ObligationReasonCode.CONTRACT_VIOLATION)
        resolved = self._resolve_payload(target)
        if isinstance(resolved, FetchFailure):
            return resolved
        payload, knowable_at, bundle = resolved
        corroborations = self._corroborate(target)
        if payload.get("gross_profit") is None:
            failover = _failover_gross_profit_from_corroborations(
                target,
                bundle,
                corroborations,
                expected_currency=payload.get("currency"),
            )
            if failover is not None:
                mm_gp, gp_origin = failover
                assert bundle.revenue_period_end is not None
                period_str = _d(bundle.revenue_period_end)
                payload["gross_profit"] = _s(mm_gp)
                payload["gross_profit_origin"] = gp_origin
                payload["operating_period_end"] = period_str
                payload.pop("operating_period_stale", None)
                payload.pop("stale_operating_period_end", None)
                vintage = dict(payload.get("vintage") or {})
                vintage["gross_profit"] = {"origin": gp_origin, "period_end": period_str, "failover": True}
                payload["vintage"] = {key: vintage[key] for key in sorted(vintage)}
        valid_from = (
            bundle.period_start or bundle.revenue_period_end or bundle.operating_period_end or knowable_at.date()
        )
        return FetchSuccess(
            raw=RawResponse(
                body=bundle.raw_bytes,
                source=DataSource.SEC,
                record_id=company_facts_record_id(target.cik),
            ),
            normalized_sha256=canonical_sha256(payload),
            valid_from=valid_from,
            transaction_time=knowable_at,
            record=NormalizedRecord(
                payload=payload, parser_version=PARSER_VERSION, mapping_version=self._mapping_version
            ),
            corroborations=corroborations,
        )

    def _listing_ratio_fields(self, target: SecTarget, bundle: FinancialFactsBundle) -> dict[str, Any]:
        from data_engine.datahub.standards.listing_unit_ratio import (
            PATTERN_PLAIN_SHARE,
            REASON_NO_ANNUAL_FILING,
            ListingUnitRatio,
        )

        if self._listing_ratio_reader is None or target.registry_unavailable:
            return {}
        ratio = self._listing_ratio_reader(target.cik, target.cutoff, target.ticker)
        if ratio.reason == REASON_NO_ANNUAL_FILING and target.predecessor_cik is not None:
            ratio = self._listing_ratio_reader(target.predecessor_cik, target.cutoff, target.ticker)
        if ratio.reason == REASON_NO_ANNUAL_FILING:
            domestic_10k = _domestic_10k_vintage(bundle)
            if domestic_10k is not None:
                filed_str = domestic_10k.get("filed")
                ratio = ListingUnitRatio(
                    Decimal(1),
                    PATTERN_PLAIN_SHARE,
                    accession=domestic_10k.get("accession"),
                    form=domestic_10k.get("form"),
                    filed=date.fromisoformat(filed_str) if isinstance(filed_str, str) and filed_str else None,
                )
        return ratio.payload_fields()

    def _resolve_headcount_fact(
        self, target: SecTarget, knowable_at: datetime
    ) -> tuple[Decimal | None, dict[str, Any] | None, datetime]:
        if self._headcount_extractor is None:
            return None, None, knowable_at
        fact = self._headcount_extractor(target.cik, target.cutoff)
        if fact is None and target.predecessor_cik is not None:
            fact = self._headcount_extractor(target.predecessor_cik, target.cutoff)
        if fact is None or fact.knowable_at.date() > target.cutoff:
            return None, None, knowable_at
        return fact.value, headcount_vintage(fact), max(knowable_at, fact.knowable_at)


def _domestic_10k_vintage(bundle: FinancialFactsBundle) -> Mapping[str, Any] | None:
    if bundle.document is None:
        return None
    for entry in bundle.vintages.values():
        if isinstance(entry, Mapping) and entry.get("form") in _FOREIGN_ANNUAL_FORMS:
            return None
    for key in ("shares_outstanding", "revenue", "gross_profit", "net_income", "total_assets"):
        candidate = bundle.vintages.get(key)
        if isinstance(candidate, Mapping) and candidate.get("form") in _DOMESTIC_10K_FORMS:
            return candidate
    return None


def _periods_differ(operating_end: object | None, revenue_end: object | None) -> bool:
    return operating_end is not None and revenue_end is not None and operating_end != revenue_end


def _fresh_shares(datum: _Datum | None, cutoff: date) -> _Datum | None:
    max_age_days = load_live_strategy_definition().eligibility.maximum_input_age_days
    if datum is None or (cutoff - datum.period_end).days > max_age_days:
        return None
    return datum


def _newest_period_end(*candidates: _Datum | None) -> date | None:
    ends = [datum.period_end for datum in candidates if datum is not None]
    return max(ends) if ends else None


def _s(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _d(value: date | None) -> str | None:
    return None if value is None else value.isoformat()


def _enrich_multi_class_shares(
    cik: int,
    facts: dict[str, Any],
    cutoff: date,
    branch: OperatingBranch,
    *,
    ruleset: ConceptMappingRuleset = DEFAULT_RULESET,
) -> FinancialFactsBundle | None:
    from data_engine.datahub.standards.filing_extraction import latest_periodic_filing, multi_class_share_entries
    from data_engine.sources import sec

    cutoff_dt = datetime.combine(cutoff, datetime.max.time(), tzinfo=UTC)
    try:
        with sec.client() as http:
            document = latest_periodic_filing(cik, http=http, cutoff=cutoff_dt)
        if document is None:
            return None
        entries = multi_class_share_entries(document)
    except Exception:  # noqa: BLE001
        return None
    if not entries:
        return None
    dei = facts.setdefault("facts", {}).setdefault("dei", {})
    units = dei.setdefault("EntityCommonStockSharesOutstanding", {}).setdefault("units", {})
    units.setdefault("shares", []).extend(entries)
    enriched_bytes = json.dumps(facts, sort_keys=True, separators=(",", ":")).encode()
    return build_bundle(facts, cutoff, branch, raw_bytes=enriched_bytes, ruleset=ruleset)


def sec_financial_fetcher(
    cik: int,
    cutoff: date,
    branch: OperatingBranch,
    *,
    ruleset: ConceptMappingRuleset = DEFAULT_RULESET,
) -> FinancialFactsBundle:
    """Default fetcher backed by the source-gateway SEC company-facts client."""
    import httpx

    from data_engine.sources import sec

    try:
        body, facts = sec.fetch_company_facts_response(cik)
    except httpx.HTTPError as error:
        raise SourceUnavailableError(str(error)) from error
    bundle = build_bundle(facts, cutoff, branch, raw_bytes=body, ruleset=ruleset)
    if bundle.shares_outstanding is None:
        enriched = _enrich_multi_class_shares(cik, facts, cutoff, branch, ruleset=ruleset)
        if enriched is not None:
            return enriched
    return bundle


def _sec_ticker(ticker: str) -> str:
    return ticker.replace(".", "-")


class PredecessorResolution(int):
    """Integer CIK carrying whether the predecessor resolution was owner-signed."""

    signed: bool = False

    def __new__(cls, val: int, *, signed: bool = False) -> PredecessorResolution:
        obj = super().__new__(cls, val)
        obj.signed = signed
        return obj


def predecessor_ciks(
    connection: psycopg.Connection[Any],
    listing_ids: Sequence[str],
    issuer_by_listing: dict[str, str] | None = None,
    *,
    candidate_ids_by_listing: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, PredecessorResolution]:
    """Resolve each listing's predecessor company-facts CIK from signed registry or capture lineage."""
    from data_engine.datahub.canonical_issuer import signed_predecessor_ciks

    resolved: dict[str, PredecessorResolution] = {}
    if issuer_by_listing:
        for listing_id, cik in signed_predecessor_ciks(
            connection, issuer_by_listing, candidate_ids_by_key=candidate_ids_by_listing
        ).items():
            resolved[listing_id] = PredecessorResolution(int(cik), signed=True)

    if listing_ids:
        rows = connection.execute(
            """
            select distinct on (o.subject_id) o.subject_id, v.source_record_id
            from staging.capture_normalized_observations o
            join staging.capture_observation_payloads p on p.observation_id = o.observation_id
            join raw.capture_source_vintages v on v.source_vintage_id = o.source_vintage_id
            where o.subject_id = any(%s)
              and o.semantic_type = 'financial-fact'
              and p.normalized_payload->>'revenue' is not null
              and v.source_record_id like 'companyfacts:CIK%%'
            order by o.subject_id, o.knowable_at desc
            """,
            (list(listing_ids),),
        ).fetchall()
        for subject_id, record_id in rows:
            digits = record_id.removeprefix("companyfacts:CIK")
            if digits.isdigit():
                resolved.setdefault(subject_id, PredecessorResolution(int(digits), signed=False))
    return resolved


def _candidate_ids_by_listing(context: RouteContext) -> dict[str, list[str]]:
    candidates: dict[str, list[str]] = {}
    for subject_id, (issuer_id, _, listing_id, _) in context.coordinates.items():
        cids = candidates.setdefault(listing_id, [issuer_id])
        if context.raw_coordinates and subject_id in context.raw_coordinates:
            raw_issuer_id = context.raw_coordinates[subject_id][0]
            if raw_issuer_id not in cids:
                cids.append(raw_issuer_id)
    return candidates


def build_route(context: RouteContext, cells: Sequence[RouteCell]) -> SecFinancialFactAdapter:
    """Resolve CIKs, issuer branches, predecessor CIKs, and concept ruleset for one run."""
    from functools import partial

    from data_engine.datahub.capture_core.concept_mapping import resolve_ruleset
    from data_engine.datahub.capture_core.headcount import PostgresHeadcountExtractor
    from data_engine.datahub.capture_core.issuer_registry import (
        persist_issuer_profiles,
        resolve_issuer_classifications,
        submissions_fetch_ids,
    )
    from data_engine.datahub.capture_core.moomoo_origin import moomoo_financials_origin
    from data_engine.datahub.standards.listing_unit_ratio import CoverRatioReader
    from data_engine.datahub.standards.planner import resolve_issuer_cik
    from data_engine.sources import sec

    connection = context.connection
    tickers = {coordinate[3] for coordinate in context.coordinates.values()}
    cik_by_ticker: dict[str, int] = {}
    for issuer_id, _, _, ticker in context.coordinates.values():
        cik = resolve_issuer_cik(connection, issuer_id, as_of=context.cutoff_date, known_at=context.cutoff)
        if cik is not None:
            cik_by_ticker[ticker] = cik
    if context.raw_coordinates:
        for raw_issuer_id, _, _, ticker in context.raw_coordinates.values():
            if ticker not in cik_by_ticker and raw_issuer_id.startswith("issuer:cik:"):
                cik_by_ticker[ticker] = int(raw_issuer_id.removeprefix("issuer:cik:"))
    unresolved = sorted(tickers - set(cik_by_ticker))
    if unresolved:
        index = sec.ticker_cik_index()
        for ticker in unresolved:
            if _sec_ticker(ticker) in index:
                cik_by_ticker[ticker] = index[_sec_ticker(ticker)]
    missing = sorted(tickers - set(cik_by_ticker))
    if missing:
        raise LookupError(f"SEC ticker mapping does not cover: {', '.join(missing)}")

    registry = resolve_issuer_classifications(cik_by_ticker)
    if connection is not None:
        issuer_ids_by_cik: dict[int, list[str]] = {}
        for iid, _, _, tkr in context.coordinates.values():
            if tkr in cik_by_ticker:
                issuer_ids_by_cik.setdefault(cik_by_ticker[tkr], []).append(iid)
        context.before_commit.append(
            partial(
                persist_issuer_profiles,
                connection,
                classifications=registry.classifications,
                issuer_ids_by_cik=issuer_ids_by_cik,
                knowable_at=context.cutoff,
                # Looked up now, so the reference names the fetch of this read and not a later tick's.
                fetch_ids=submissions_fetch_ids(connection, list(registry.classifications)),
            )
        )
    classifications = registry.classifications
    listing_ids = [coordinate[2] for coordinate in context.coordinates.values()]
    issuer_by_listing = {coordinate[2]: coordinate[0] for coordinate in context.coordinates.values()}
    predecessors = (
        predecessor_ciks(
            connection,
            listing_ids,
            issuer_by_listing,
            candidate_ids_by_listing=_candidate_ids_by_listing(context),
        )
        if connection is not None
        else {}
    )
    targets: dict[str, SecTarget] = {}
    for cell in cells:
        cik = cik_by_ticker[cell.ticker]
        pred = predecessors.get(cell.listing_id)
        has_pred = pred is not None and pred != cik
        targets[cell.work_item_id] = SecTarget(
            cik=cik,
            cutoff=context.cutoff_date,
            issuer_id=cell.issuer_id,
            instrument_id=cell.instrument_id,
            listing_id=cell.listing_id,
            operating_branch=(
                classifications[cik].operating_branch if cik in classifications else OperatingBranch.NON_FINANCIAL
            ),
            registry_unavailable=cik in registry.unavailable,
            predecessor_cik=int(pred) if pred is not None and has_pred else None,
            predecessor_signed=getattr(pred, "signed", False) if pred is not None and has_pred else False,
            statement_filings=classifications[cik].statement_filings if cik in classifications else (),
            ticker=cell.ticker,
            sic=classifications[cik].sic if cik in classifications else None,
        )
    ruleset = resolve_ruleset(connection)
    second_origin = moomoo_financials_origin()
    return SecFinancialFactAdapter(
        targets,
        partial(sec_financial_fetcher, ruleset=ruleset),
        headcount_extractor=None if connection is None else PostgresHeadcountExtractor(connection),
        mapping_version=f"{MAPPING_VERSION}+{ruleset.content_sha256[:12]}",
        corroborating_origins=() if second_origin is None else (second_origin,),
        ruleset=ruleset,
        listing_ratio_reader=CoverRatioReader(),
    )
