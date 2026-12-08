"""Inline-XBRL segment revenue extraction (#772, #830)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from factors.shared.extraction import (
    RULE_ELIMINATION_PARTITION,
    RULE_SINGLE_SEGMENT,
    RULE_SUBTOTAL_FREE_ELIMINATION_PARTITION,
    RULE_SUBTOTAL_FREE_PARTITION,
    Candidate,
    Partition,
    PartitionRefusal,
    SetPartition,
    select_exhaustive_partition,
    select_first_balancing_set,
)

from data_engine.contracts.standards import MetricStandard
from data_engine.datahub._helpers import OBSERVATION_VINTAGE_JOIN, calibrated_confidence_for, execute_many
from data_engine.datahub.capture_core.concept_mapping import DEFAULT_RULESET
from data_engine.datahub.capture_core.source_registrations import AsOfAxis, knowable_instant
from data_engine.datahub.standards.filing_extraction import (
    ExtractionOutcome,
    fetch_annual_filing,
    filing_plain_text,
    require_annual_filing,
)
from data_engine.datahub.standards.inline_xbrl import InlineXbrl, TaggedFact
from data_engine.sources import llm

_SEGMENT_COUNT_CONCEPTS = ("us-gaap:NumberOfReportableSegments", "us-gaap:NumberOfOperatingSegments")
_SINGLE_SEGMENT_SPAN = 240
_STATEMENT_LEAD = 90


@dataclass(frozen=True)
class DeclaredSegmentCount:
    concept: str
    value: int | None
    period_end: date
    statement: str | None

    @property
    def evidence(self) -> str:
        return f"{self.concept}={self.value}@{self.period_end.isoformat()}"


def declared_segment_count(filing: bytes | InlineXbrl) -> DeclaredSegmentCount | None:
    """Return whole-filer segment count at the latest tagged period."""
    document = filing if isinstance(filing, InlineXbrl) else InlineXbrl(filing)
    stated: dict[str, list[TaggedFact]] = {}
    for fact in document.facts(_SEGMENT_COUNT_CONCEPTS):
        if not fact.context.dimensions:
            stated.setdefault(fact.concept, []).append(fact)
    for concept in _SEGMENT_COUNT_CONCEPTS:
        facts = stated.get(concept)
        if not facts:
            continue
        latest = max(fact.context.end for fact in facts)
        at_latest = [fact for fact in facts if fact.context.end == latest]
        values = {
            int(fact.value) if fact.value is not None and fact.value == fact.value.to_integral_value() else None
            for fact in at_latest
        }
        value = values.pop() if len(values) == 1 else None
        printed = [fact.offset for fact in at_latest if not fact.hidden]
        statement = (
            document.sentence_at(printed[0], lead=_STATEMENT_LEAD, span=_SINGLE_SEGMENT_SPAN)
            if value is not None and printed
            else None
        )
        return DeclaredSegmentCount(concept, value, latest, statement)
    return None


def _ruleset_concepts(*fields: str) -> tuple[str, ...]:
    names: dict[str, None] = {}
    for field in fields:
        mapping = DEFAULT_RULESET.mapping_for(field)
        if mapping is None:
            raise LookupError(f"the concept ruleset declares no {field!r} field")
        for item in mapping.concepts:
            names.setdefault(f"{item.taxonomy}:{item.concept}", None)
    return tuple(names)


_REVENUE_CONCEPTS = _ruleset_concepts("revenue", "bank_revenue")
_SEGMENT_AXIS = "us-gaap:StatementBusinessSegmentsAxis"
_PRODUCT_AXIS = "srt:ProductOrServiceAxis"
_CONSOLIDATION_AXIS = "srt:ConsolidationItemsAxis"
_OPERATING_SEGMENTS = (_CONSOLIDATION_AXIS, "us-gaap:OperatingSegmentsMember")
_ANNUAL_DAYS = range(340, 381)
_CAMEL_CASE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_MINOR_WORDS = frozenset({"And", "Of", "The", "For", "In", "To", "On"})
_GEOGRAPHIC_REGION_NAMES = frozenset(
    "americas|the americas|north america|latin america|south america|central america|united states|u s|us|usa|"
    "u s a|united kingdom|uk|u k|international|europe|emea|europe middle east and africa|europe middle east africa|"
    "greater china|china|mainland china|prc|japan|asia|asia pacific|apac|rest of asia pacific|other asia pacific|"
    "all other asia|rest of world|rest of the world|other countries|other regions|other international|other foreign|"
    "foreign|domestic".split("|")
)


def _is_geographic_member(member: str) -> bool:
    clean = member.strip()
    if clean.lower().startswith("country:"):
        return True
    normalized = re.sub(r"[^a-z0-9]+", " ", segment_name_for(clean).lower()).strip()
    return normalized in _GEOGRAPHIC_REGION_NAMES


_SHAPES = (("segment-axis", ()), ("operating-segments", (_OPERATING_SEGMENTS,)))
_RECONCILING_LABELS = {
    "CorporateNonSegmentMember": "Corporate and other",
    "CorporateAndReconcilingItemsMember": "Corporate and reconciling items",
    "CorporateReconcilingItemsAndEliminationsMember": "Corporate items",
    "MaterialReconcilingItemsMember": "Reconciling items",
    "SegmentReconcilingItemsMember": "Reconciling items",
}


@dataclass(frozen=True)
class TaggedSegments:
    concept: str
    shape: str
    period_end: date
    parts: tuple[tuple[str, Decimal], ...]
    scale: int
    refusal: str | None = None
    reconciling: tuple[tuple[str, Decimal], ...] = ()
    eliminations: tuple[tuple[str, Decimal], ...] = ()
    #: The parts without the members that are subtotals or second spellings of others, and the
    #: names of those members. The set is tried as tagged first; this variant only after it fails.
    without_subtotals: tuple[tuple[str, Decimal], ...] = ()
    subtotals: tuple[str, ...] = ()

    @property
    def subtotals_removed(self) -> bool:
        return bool(self.subtotals) and not self.without_subtotals

    @property
    def label(self) -> str:
        concept = self.concept.split(":", 1)[-1]
        label = concept if self.shape == "all" else f"{concept} ({self.shape.replace('-', ' ')} only)"
        return f"{label} without subtotals" if self.subtotals_removed else label


def _collect_axis_members(
    current: Sequence[TaggedFact],
    axis: str,
    extra: tuple[tuple[str, str], ...] = (),
    scale: int = 0,
) -> tuple[dict[str, set[Decimal | None]], int]:
    members: dict[str, set[Decimal | None]] = {}
    for fact in current:
        dimensions = dict(fact.context.dimensions)
        member = dimensions.pop(axis, "")
        if member and tuple(dimensions.items()) == extra:
            members.setdefault(member, set()).add(fact.value)
            scale = max(scale, fact.scale)
    return members, scale


def _reconciling_items(current: Sequence[TaggedFact]) -> tuple[tuple[str, Decimal], ...]:
    items: dict[str, set[Decimal]] = {}
    for fact in current:
        if len(fact.context.dimensions) != 1 or fact.value is None or fact.value <= 0:
            continue
        ((axis, member),) = fact.context.dimensions
        if axis == _CONSOLIDATION_AXIS and member.split(":", 1)[-1] in _RECONCILING_LABELS:
            items.setdefault(member, set()).add(fact.value)
    return tuple(sorted((member, min(values)) for member, values in items.items() if len(values) == 1))


#: An intersegment elimination member only. A member that also names corporate or other
#: reconciling items (`CorporateReconcilingItemsAndEliminationsMember`) is no elimination alone.
_ELIMINATION_WORD = re.compile(r"^(?!.*(?:corporate|reconciling|other|unallocated)).*elimination", re.IGNORECASE)
_SUBTOTAL_SEARCH_LIMIT = 14


def _eliminations(current: Sequence[TaggedFact]) -> tuple[tuple[str, Decimal], ...]:
    """Negative intersegment eliminations on the consolidation axis: the revenue the segments
    sold to each other, which the filer subtracts from their sum to reach consolidated revenue."""
    items: dict[str, set[Decimal]] = {}
    for fact in current:
        if len(fact.context.dimensions) != 1 or fact.value is None or fact.value >= 0:
            continue
        ((axis, member),) = fact.context.dimensions
        if axis == _CONSOLIDATION_AXIS and _ELIMINATION_WORD.search(member.split(":", 1)[-1]):
            items.setdefault(member, set()).add(fact.value)
    return tuple(sorted((member, min(values)) for member, values in items.items() if len(values) == 1))


def _is_sum_of_others(value: Decimal, others: Sequence[Decimal], unit: Decimal) -> bool:
    """`value` equals the sum of two or more of `others` within their rounding: half of the printed
    unit for each figure. LIN's 15,208M Americas is no sum of 6,661M and 8,549M (15,210M)."""
    positive = [other for other in others if other > 0]
    if value <= 0 or len(positive) < 2 or len(positive) > _SUBTOTAL_SEARCH_LIMIT:
        return False
    # The most addends that reach each sum: a single member equal to `value` hides no sum of two.
    sums: dict[Decimal, int] = {Decimal(0): 0}
    for other in positive:
        for subtotal, count in list(sums.items()):
            sums[subtotal + other] = max(sums.get(subtotal + other, 0), count + 1)
    return any(count >= 2 and abs(subtotal - value) <= (count + 1) * unit / 2 for subtotal, count in sums.items())


def _without_subtotals(
    parts: tuple[tuple[str, Decimal], ...], unit: Decimal
) -> tuple[tuple[tuple[str, Decimal], ...], tuple[str, ...]]:
    """The segments without a member that repeats another under a second spelling (COO) or that
    is the sum of other members on the same axis, a subtotal such as MDT
    `TotalReportableSegmentsMember` or WEC `PublicUtilityMember` (#1851)."""
    dropped: list[str] = []
    unique: list[tuple[str, Decimal]] = []
    seen: set[tuple[str, Decimal]] = set()
    for member, value in parts:
        key = (re.sub(r"[^a-z0-9]", "", segment_name_for(member).lower()), value)
        if key in seen:
            dropped.append(member)
            continue
        seen.add(key)
        unique.append((member, value))
    remaining = list(unique)
    for member, value in sorted(unique, key=lambda part: part[1], reverse=True):
        others = [(m, v) for m, v in remaining if m != member]
        if _is_sum_of_others(value, [v for _, v in others], unit):
            remaining = others
            dropped.append(member)
    return tuple(sorted(remaining)), tuple(dropped)


def tagged_segment_revenues(filing: bytes | InlineXbrl) -> tuple[TaggedSegments, ...]:
    """Return candidate annual segment revenue sets ordered by priority."""
    document = filing if isinstance(filing, InlineXbrl) else InlineXbrl(filing)
    facts = [
        fact
        for fact in document.facts(_REVENUE_CONCEPTS)
        if fact.context.days is not None and fact.context.days in _ANNUAL_DAYS
    ]
    if not facts:
        return ()
    latest = max(fact.context.end for fact in facts)
    found: list[TaggedSegments] = []
    for concept in _REVENUE_CONCEPTS:
        current = [fact for fact in facts if fact.concept == concept and fact.context.end == latest]
        reconciling = _reconciling_items(current)
        eliminations = _eliminations(current)
        by_shape: dict[str, dict[str, set[Decimal | None]]] = {}
        scale = 0
        for shape, extra in _SHAPES:
            members, scale = _collect_axis_members(current, _SEGMENT_AXIS, extra, scale)
            if members:
                by_shape[shape] = members
        union: dict[str, set[Decimal | None]] = {}
        for members in by_shape.values():
            for member, values in members.items():
                union.setdefault(member, set()).update(values)
        candidates = [("all", union)] if union else []
        candidates += [(shape, members) for shape, members in by_shape.items() if members != union]
        concept_sets = [
            _tagged_set(concept, shape, latest, members, scale, reconciling, eliminations)
            for shape, members in candidates
        ]
        found.extend(concept_sets)
        if concept_sets and all(seg.refusal == "geographic_axis_members" for seg in concept_sets):
            prod_members, prod_scale = _collect_axis_members(current, _PRODUCT_AXIS, scale=scale)
            if "us-gaap:ProductMember" in prod_members and any(
                m not in ("us-gaap:ProductMember", "us-gaap:ServiceMember") for m in prod_members
            ):
                prod_members.pop("us-gaap:ProductMember", None)
            if prod_members:
                prod_set = _tagged_set(
                    concept,
                    "product-axis",
                    latest,
                    prod_members,
                    prod_scale,
                    reconciling,
                    eliminations,
                    check_geographic=False,
                )
                if prod_set.refusal is None and prod_set.parts:
                    found.append(prod_set)
    return tuple(found)


def _tagged_set(
    concept: str,
    shape: str,
    period_end: date,
    members: dict[str, set[Decimal | None]],
    scale: int,
    reconciling: tuple[tuple[str, Decimal], ...],
    eliminations: tuple[tuple[str, Decimal], ...] = (),
    *,
    check_geographic: bool = True,
) -> TaggedSegments:
    refusal: str | None = None
    parts: tuple[tuple[str, Decimal], ...] = ()
    without: tuple[tuple[str, Decimal], ...] = ()
    subtotals: tuple[str, ...] = ()
    if any(None in tagged for tagged in members.values()):
        refusal = "unreadable_value"
    elif any(len(tagged) > 1 for tagged in members.values()):
        refusal = "member_tagged_twice"
    else:
        parts = tuple(sorted((member, value) for member, (value,) in members.items() if value is not None))
        if any(value < 0 for _, value in parts):
            refusal, parts = "negative_part", ()
        elif check_geographic and parts and all(_is_geographic_member(member) for member, _ in parts):
            refusal, parts = "geographic_axis_members", ()
        else:
            without, subtotals = _without_subtotals(parts, Decimal(10) ** scale)
    return TaggedSegments(
        concept,
        shape,
        period_end,
        parts,
        scale,
        refusal,
        () if refusal else reconciling,
        () if refusal else eliminations,
        without if subtotals else (),
        subtotals,
    )


@dataclass(frozen=True)
class TaggedPartition:
    segments: TaggedSegments
    parts: tuple[tuple[str, Decimal], ...]
    reconciling: str | None
    verdict: Partition
    elimination: str | None = None

    @property
    def extractor(self) -> str:
        """The rule that accepted the set, so that `withdrawn_extractors` can retract one rule."""
        if self.segments.subtotals_removed:
            return RULE_SUBTOTAL_FREE_ELIMINATION_PARTITION if self.elimination else RULE_SUBTOTAL_FREE_PARTITION
        return RULE_ELIMINATION_PARTITION if self.elimination else self.verdict.extractor


def accepted_tagged_partition(
    tagged: Sequence[TaggedSegments], *, total: Decimal, period_end: date | None
) -> TaggedPartition | list[str]:
    """Select the first balancing tagged segment set. The sets are tried as tagged (plain, then
    with one reconciling item), then closed by one tagged elimination, and only then without
    subtotals: a tagged elimination is the filer's own fact, a subtotal is an inference from sums."""
    refusals: list[str] = []
    eligible: list[TaggedSegments] = []
    for segments in tagged:
        if segments.refusal is not None:
            refusals.append(f"{segments.label}: {segments.refusal}")
        elif period_end is not None and segments.period_end != period_end:
            refusals.append(f"{segments.label}: tagged for {segments.period_end}, revenue on file is for {period_end}")
        else:
            eligible.append(segments)
    result = select_first_balancing_set(
        [[Candidate(float(value), member) for member, value in segments.parts] for segments in eligible],
        total=total,
        tolerances=[SEGMENT_TOLERANCE * Decimal(10) ** segments.scale for segments in eligible],
        completions=[
            [Candidate(float(value), member) for member, value in segments.reconciling] for segments in eligible
        ],
    )
    if isinstance(result, SetPartition):
        segments = eligible[result.set_index]
        parts = segments.parts
        completion = None
        if result.completion_index is not None:
            completion = segments.reconciling[result.completion_index]
            parts = (*parts, completion)
        return TaggedPartition(segments, parts, completion[0] if completion else None, result.partition)
    for segments, refusal in zip(eligible, result, strict=False):
        if (closed := _closed_by_elimination(segments, refusal, total=total)) is not None:
            return closed
    variants = [
        dataclasses.replace(segments, parts=segments.without_subtotals, without_subtotals=())
        for segments in eligible
        if segments.without_subtotals
    ]
    if variants:
        accepted = accepted_tagged_partition(variants, total=total, period_end=period_end)
        if isinstance(accepted, TaggedPartition):
            return accepted
        refusals.extend(accepted)
    for segments, refusal in zip(eligible, result, strict=False):
        refusals.append(f"{segments.label}: {refusal.value} ({len(segments.parts)} members)")
        if refusal is PartitionRefusal.SHORT and segments.reconciling:
            refusals.append(f"{segments.label}: no single reconciling item closes it")
    return refusals


def segment_name_for(member: str) -> str:
    local = member.split(":", 1)[-1]
    if local in _RECONCILING_LABELS:
        return _RECONCILING_LABELS[local]
    local = re.sub(r"(?:Segments?)?Member$", "", local) or local
    words = _CAMEL_CASE.sub(" ", local).split()
    return " ".join([words[0], *(word.lower() if word in _MINOR_WORDS else word for word in words[1:])])


_SINGLE_SEGMENT = re.compile(
    r"\b(?:one|a\s+single|single)\s+(?:operating|reportable)"
    r"(?:\s+and\s+(?:operating|reportable))?\s+segment\b",
    re.IGNORECASE,
)


def single_segment_statement(text: str) -> str | None:
    match = _SINGLE_SEGMENT.search(text)
    if match is None:
        return None
    start = max(0, match.start() - _STATEMENT_LEAD)
    return " ".join(text[start : match.end() + _SINGLE_SEGMENT_SPAN].split())


_SEGMENT_NOTE = "us-gaap:SegmentReportingDisclosureTextBlock"
_SEGMENT_NOTE_LIMIT = 6000
_BUSINESS_CONCEPTS = (
    "us-gaap:NatureOfOperations",
    "us-gaap:BusinessDescriptionAndBasisOfPresentationTextBlock",
    "us-gaap:OrganizationConsolidationAndPresentationOfFinancialStatementsDisclosureTextBlock",
    "us-gaap:OrganizationConsolidationAndPresentationOfFinancialStatementsDisclosureAndSignificantAccountingPoliciesTextBlock",
    "us-gaap:OrganizationConsolidationBasisOfPresentationBusinessDescriptionAndAccountingPoliciesTextBlock",
)
_BUSINESS_SPAN = 320
_BUSINESS_MARKER = " Business: "
_DESCRIPTION_LIMIT = 720


def single_segment_description(document: InlineXbrl, declared: DeclaredSegmentCount, body: bytes) -> str | None:
    """Build classifier description for a single-segment issuer."""
    note = document.text_block(_SEGMENT_NOTE, limit=_SEGMENT_NOTE_LIMIT)
    if note:
        declaration: str | None = single_segment_statement(note) or note[: _STATEMENT_LEAD + _SINGLE_SEGMENT_SPAN]
    else:
        declaration = declared.statement or single_segment_statement(filing_plain_text(body))
    business = next(
        (found for concept in _BUSINESS_CONCEPTS if (found := document.text_block(concept, limit=_BUSINESS_SPAN))),
        None,
    )
    if business is None:
        return declaration
    return f"{declaration or ''}{_BUSINESS_MARKER}{business}".strip()


SEGMENT_TOLERANCE = Decimal("5")

_CONSOLIDATED_REVENUE_SQL = (
    "select p.normalized_payload->>'revenue', p.normalized_payload->>'revenue_period_end' "
    + OBSERVATION_VINTAGE_JOIN
    + " where o.semantic_type = 'financial-fact' and v.source_record_id = %s and o.knowable_at <= %s"
    " and p.normalized_payload->>'revenue' is not null"
    " and p.normalized_payload->>'revenue_period_end' is not null"
    " order by o.knowable_at desc limit 1"
)


@dataclass(frozen=True)
class ConsolidatedRevenue:
    value: Decimal
    period_end: date


def _closed_by_elimination(
    segments: TaggedSegments, refusal: PartitionRefusal, *, total: Decimal
) -> TaggedPartition | None:
    """Segments that sum over consolidated revenue by exactly one tagged intersegment elimination
    (#1851: 15 of 30 S&P 500 refusals sampled on staging). The segments stay gross; the
    elimination is the partition residual, which theme purity flags as `partition_residual`."""
    if refusal is not PartitionRefusal.OVER:
        return None
    tolerance = SEGMENT_TOLERANCE * Decimal(10) ** segments.scale
    candidates = [Candidate(float(value), member) for member, value in segments.parts]
    for member, value in segments.eliminations:
        verdict = select_exhaustive_partition(
            [*candidates, Candidate(float(value), member)], total=total, tolerance=tolerance
        )
        if isinstance(verdict, Partition):
            gross = sum((part for _, part in segments.parts), Decimal(0))
            partition = Partition(
                candidate_indices=tuple(range(len(segments.parts))),
                total=total,
                parts_sum=gross,
                residual=total - gross,
                extractor=verdict.extractor,
                reason=f"{len(segments.parts)} parts sum to {gross}; the elimination {member} of {value} closes {total}",
            )
            return TaggedPartition(segments, segments.parts, None, partition, elimination=member)
    return None


def consolidated_revenue(connection: Any, cik: int, *, cutoff: datetime) -> ConsolidatedRevenue | None:
    row = connection.execute(_CONSOLIDATED_REVENUE_SQL, (f"companyfacts:CIK{cik:010d}", cutoff)).fetchone()
    if row is None or row[0] is None or row[1] is None:
        return None
    return ConsolidatedRevenue(value=Decimal(str(row[0])), period_end=date.fromisoformat(str(row[1])))


SEGMENT_SOURCE = "10k-segment-extraction"


def partition_id_for(cik: int, period_end: date, parts: Sequence[tuple[str, Decimal]], *, extractor: str) -> str:
    canonical = json.dumps(
        {
            "cik": cik,
            "period_end": period_end.isoformat(),
            "parts": sorted((name, str(value)) for name, value in parts),
            "extractor": extractor,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return "segment-partition:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def partition_already_recorded(connection: Any, partition_id: str) -> bool:
    row = connection.execute(
        "select 1 from staging.issuer_segment_revenue_facts where partition_id = %s limit 1",
        (partition_id,),
    ).fetchone()
    return row is not None


def record_segment_partition(
    connection: Any,
    *,
    cik: int,
    partition_id: str,
    period_end: date,
    parts: Sequence[tuple[str, Decimal]],
    partition_total: Decimal,
    partition_residual: Decimal,
    knowable_at: datetime,
    evidence_ref: str,
    extractor: str,
    confidence: Decimal,
) -> int:
    query = (
        "insert into staging.issuer_segment_revenue_facts "
        "(cik, segment_name, segment_revenue, partition_id, partition_total, partition_residual, "
        "knowable_at, period_end, source, evidence_ref, extractor, confidence) "
        "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
    )
    rows = [
        (
            cik,
            name,
            revenue,
            partition_id,
            partition_total,
            partition_residual,
            knowable_at,
            period_end,
            SEGMENT_SOURCE,
            evidence_ref,
            extractor,
            confidence,
        )
        for name, revenue in parts
    ]
    return execute_many(connection, query, rows)


SINGLE_SEGMENT_NAME = "Single reportable segment"


def _doc_outcome(
    cik: int, status: Any, document: Any, *, detail: str, extractor: str | None = None
) -> ExtractionOutcome:
    return ExtractionOutcome(
        cik,
        status,
        extractor=extractor or ExtractionOutcome.extractor,
        accession=document.accession,
        form=document.form,
        filing_date=document.filing_date,
        detail=detail,
    )


def _land_partition(
    connection: Any,
    *,
    record_cik: int,
    document: Any,
    oracle: ConsolidatedRevenue,
    parts: Sequence[tuple[str, Decimal]],
    residual: Decimal,
    extractor: str,
    evidence_ref: str,
    standard: MetricStandard,
    write: bool,
    summary: str,
    note: str = "",
) -> ExtractionOutcome:
    partition_id = partition_id_for(record_cik, oracle.period_end, parts, extractor=extractor)
    if not write:
        return _doc_outcome(record_cik, "resolved", document, extractor=extractor, detail=f"would land {summary}{note}")
    if partition_already_recorded(connection, partition_id):
        return _doc_outcome(
            record_cik,
            "already_recorded",
            document,
            extractor=extractor,
            detail=f"{partition_id} already holds {summary}",
        )
    record_segment_partition(
        connection,
        cik=record_cik,
        partition_id=partition_id,
        period_end=oracle.period_end,
        parts=parts,
        partition_total=oracle.value,
        partition_residual=residual,
        knowable_at=knowable_instant(AsOfAxis.ACCESSION, document.filing_date),
        evidence_ref=evidence_ref,
        extractor=extractor,
        confidence=calibrated_confidence_for(
            standard.confidence_policy_id,
            extractor,
            case_id=f"segment:{partition_id}",
            evidence_id=evidence_ref,
        ),
    )
    return _doc_outcome(
        record_cik, "resolved", document, extractor=extractor, detail=f"{partition_id} landed {summary}{note}"
    )


def _llm_segment_table_fallback(
    connection: Any,
    *,
    cik: int,
    record_cik: int,
    document: Any,
    oracle: ConsolidatedRevenue,
    standard: MetricStandard,
    write: bool,
    issuer_label: str | None = None,
    transport: Any | None = None,
) -> ExtractionOutcome | None:
    """Fallback LLM segment-table extraction under the sum-to-revenue balance check."""
    if not llm.is_configured():
        return None
    try:
        extraction = llm.extract_segment_revenue_from_filing(
            connection if write else None,
            cik=cik,
            accession=document.accession,
            issuer_label=issuer_label or f"CIK {cik}",
            consolidated_revenue=oracle.value,
            period_end=oracle.period_end.isoformat(),
            filing_text=filing_plain_text(document.body),
            caller=f"standard-backfill:{standard.metric}",
            standard=standard.metric,
            persist=write,
            transport=transport,
        )
    except Exception:  # noqa: BLE001
        return None
    if len(extraction.parts) < 2:
        return None
    candidates = [Candidate(float(val), name) for name, val in extraction.parts]
    tolerance = max(SEGMENT_TOLERANCE, oracle.value * Decimal("0.01"))
    verdict = select_exhaustive_partition(candidates, total=oracle.value, tolerance=tolerance)
    if not isinstance(verdict, Partition):
        return None
    extractor = f"model:{extraction.invocation.model}"
    desc_payload = {
        name: extraction.descriptions[name]
        for name, _ in extraction.parts
        if name in extraction.descriptions and extraction.descriptions[name]
    }
    desc_ref = (
        f" segment_descriptions={json.dumps(desc_payload, sort_keys=True, separators=(',', ':'))}"
        if desc_payload
        else ""
    )
    base_ref = f"accession={document.accession} form={document.form} recall=llm-table{desc_ref}"
    named = ", ".join(f"{name}={val}" for name, val in extraction.parts)
    return _land_partition(
        connection,
        record_cik=record_cik,
        document=document,
        oracle=oracle,
        parts=extraction.parts,
        residual=verdict.residual,
        extractor=extractor,
        evidence_ref=base_ref,
        standard=standard,
        write=write,
        summary=f"{len(extraction.parts)} parts (LLM table) accounting for {verdict.total} (residual {verdict.residual}): {named}",
    )


def extract_segment_revenue(
    cik: int,
    *,
    connection: Any,
    http: Any,
    gateway: Any,
    standard: MetricStandard,
    cutoff: datetime,
    write: bool,
    store: Any = None,
    record_cik: int | None = None,
    issuer_label: str | None = None,
    model_transport: Any | None = None,
    **_unused: Any,
) -> ExtractionOutcome:
    """Extract and balance iXBRL segment revenues and persist."""
    del store
    record_cik = cik if record_cik is None else record_cik
    document = require_annual_filing(
        cik,
        http=http,
        gateway=gateway,
        cutoff=cutoff,
        no_filing_detail="no 10-K/20-F at or before the cutoff",
        fetcher=fetch_annual_filing,
    )
    if isinstance(document, ExtractionOutcome):
        return document

    oracle = consolidated_revenue(connection, record_cik, cutoff=cutoff)
    xbrl = InlineXbrl(document.body)
    declared = declared_segment_count(xbrl)
    base_ref = f"accession={document.accession} form={document.form}"
    if declared is not None and declared.value == 1 and oracle is not None:
        if declared.period_end != oracle.period_end:
            return _doc_outcome(
                cik,
                "no_candidate",
                document,
                detail=(
                    f"declares a single segment for {declared.period_end} ({declared.concept}), but "
                    f"the consolidated revenue on file is for {oracle.period_end}"
                ),
            )
        statement = single_segment_description(xbrl, declared, document.body)
        stmt_ref = f" single_segment_statement={statement[:_DESCRIPTION_LIMIT]}" if statement else ""
        return _land_partition(
            connection,
            record_cik=record_cik,
            document=document,
            oracle=oracle,
            parts=[(SINGLE_SEGMENT_NAME, oracle.value)],
            residual=Decimal(0),
            extractor=RULE_SINGLE_SEGMENT,
            evidence_ref=f"{base_ref} segment_count={declared.evidence}{stmt_ref}",
            standard=standard,
            write=write,
            summary=(
                f"1 segment (the whole issuer) accounting for {oracle.value} for {oracle.period_end}, "
                f"declared as {declared.evidence}"
            ),
            note=f": {(statement or '')[:160]}",
        )

    if tagged := tagged_segment_revenues(xbrl):
        accepted = (
            [f"{s.label}: {PartitionRefusal.NO_TOTAL.value}" for s in tagged]
            if oracle is None
            else accepted_tagged_partition(tagged, total=oracle.value, period_end=oracle.period_end)
        )
        if oracle is None or isinstance(accepted, list):
            refusals = accepted if isinstance(accepted, list) else []
            return _doc_outcome(
                cik,
                "no_candidate",
                document,
                detail=f"tagged segment revenue accounts for no consolidated revenue ({'; '.join(refusals)})",
            )
        parts = [(segment_name_for(member), value) for member, value in accepted.parts]
        named = ", ".join(f"{name}={value}" for name, value in parts)
        verdict = accepted.verdict
        reconciling_ref = f" reconciling={accepted.reconciling}" if accepted.reconciling else ""
        reconciling_ref += f" elimination={accepted.elimination}" if accepted.elimination else ""
        if accepted.segments.subtotals_removed:
            reconciling_ref += f" subtotals={','.join(accepted.segments.subtotals)}"
        members_csv = ",".join(member for member, _ in accepted.segments.parts)
        return _land_partition(
            connection,
            record_cik=record_cik,
            document=document,
            oracle=oracle,
            parts=parts,
            residual=Decimal(str(verdict.residual)),
            extractor=accepted.extractor,
            evidence_ref=(
                f"{base_ref} recall=xbrl concept={accepted.segments.concept} "
                f"shape={accepted.segments.shape} members={members_csv}{reconciling_ref}"
            ),
            standard=standard,
            write=write,
            summary=(
                f"{len(parts)} parts accounting for {verdict.total} (residual {verdict.residual}) "
                f"for {oracle.period_end}: {named}"
            ),
        )

    if oracle is not None:
        if (
            fallback := _llm_segment_table_fallback(
                connection,
                cik=cik,
                record_cik=record_cik,
                document=document,
                oracle=oracle,
                standard=standard,
                write=write,
                issuer_label=issuer_label,
                transport=model_transport,
            )
        ) is not None:
            return fallback

    if declared is not None and declared.value == 1:
        detail = (
            f"declares a single segment ({declared.evidence}), but this environment holds no "
            "consolidated revenue to file the partition against"
        )
    else:
        detail = "the filing tags no segment revenue on the business-segment axis for its latest year"
    return _doc_outcome(cik, "no_candidate", document, detail=detail)
