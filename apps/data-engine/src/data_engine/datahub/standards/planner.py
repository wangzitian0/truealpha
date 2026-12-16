"""PIT missing-cell planner for `(standard, issuer)` cells (#733, #1519)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from truealpha_contracts.confidence_bands import confidence_band_thresholds

from data_engine.contracts.standards import FactPlane, MetricStandard
from data_engine.datahub._helpers import has_table, safe_fetchall
from data_engine.datahub.canonical_issuer import signed_predecessor_ciks
from data_engine.datahub.capture_core.headcount import is_eligible_headcount_row
from data_engine.datahub.capture_core.universe_corpus import TOPT_CORPUS_FILENAME, load_corpus
from data_engine.datahub.capture_core.universe_plane import resolve_universe_corpus
from data_engine.datahub.primary_listing import choose_primary_listings
from data_engine.datahub.resolve_coordinates import alias_of, is_uuid, lookup_entity

TOPT_UNIVERSE = "topt"
_HEADCOUNT_TABLE = "staging.issuer_headcount_facts"
_BATCH_NEWER_ANNUAL_FILING_SQL = """
with candidates as (
    select *
    from unnest(%s::bigint[], %s::text[], %s::text[], %s::timestamptz[])
        as t(cik, filing_prefix, companyfacts_id, fact_knowable_at)
)
select distinct c.cik
from candidates c
join raw.fetches f
  on f.source = 'sec'
 and substring(f.source_record_id from '^filing-document:CIK[^:]+:') = c.filing_prefix
 and f.source_published_at > c.fact_knowable_at
 and f.source_published_at <= %s
 and coalesce(f.metadata->>'form', '10-K') in ('10-K', '20-F')
union
select distinct c.cik
from candidates c
join raw.capture_source_vintages v
  on v.source_record_id = c.companyfacts_id
join staging.capture_normalized_observations o
  on o.source_vintage_id = v.source_vintage_id
join staging.capture_observation_payloads p
  on p.observation_id = o.observation_id
where o.semantic_type = 'financial-fact'
  and o.knowable_at > c.fact_knowable_at
  and o.knowable_at <= %s
  and p.normalized_payload->'vintage'->'revenue'->>'form' in ('10-K', '20-F')
"""

OpenReason = Literal["no_fact", "seed_only", "stale"]


@dataclass(frozen=True)
class UniverseIssuer:
    issuer_id: str
    ticker: str
    listing_id: str
    cik: int | None
    predecessor_cik: int | None = None


@dataclass(frozen=True)
class OpenCell:
    issuer: UniverseIssuer
    reason: OpenReason
    best_source: str | None
    best_knowable_at: datetime | None


def resolve_issuer_cik(connection: Any, issuer_id: str, *, as_of: date, known_at: datetime) -> int | None:
    """Resolve issuer id to integer CIK."""
    if issuer_id.startswith("issuer:cik:"):
        return int(issuer_id.removeprefix("issuer:cik:"))
    if connection is None:
        return None
    try:
        entity = (
            issuer_id
            if is_uuid(issuer_id)
            else lookup_entity(connection, issuer_id, "issuer", as_of=as_of, known_at=known_at)
        )
        cik_val = alias_of(connection, entity, "cik", valid_at=as_of, known_at=known_at) if entity is not None else None
        return int(cik_val) if cik_val is not None else None
    except Exception:  # noqa: BLE001
        return None


def universe_issuers(connection: Any, universe: str, *, cutoff: datetime | None = None) -> list[UniverseIssuer]:
    known_at = cutoff.astimezone(UTC) if cutoff is not None else datetime.now(UTC)
    as_of = known_at.date()
    corpus = (
        load_corpus(TOPT_CORPUS_FILENAME)
        if universe == TOPT_UNIVERSE
        else resolve_universe_corpus(connection, universe)
    )
    rows_by_issuer: dict[str, list[list[str]]] = {}
    for row in corpus["denominator"]["instruments"]:
        rows_by_issuer.setdefault(row[0], []).append(row)
    primary = choose_primary_listings(
        connection,
        {issuer_id: [row[2] for row in rows] for issuer_id, rows in rows_by_issuer.items()},
        known_at=known_at,
    )
    issuers: dict[str, UniverseIssuer] = {}
    for issuer_id, rows in rows_by_issuer.items():
        _issuer, _security_id, listing_id, ticker = next((row for row in rows if row[2] == primary[issuer_id]), rows[0])
        cik = resolve_issuer_cik(connection, issuer_id, as_of=as_of, known_at=known_at)
        issuers[issuer_id] = UniverseIssuer(issuer_id=issuer_id, ticker=ticker, listing_id=listing_id, cik=cik)
    predecessors = signed_predecessor_ciks(connection, {issuer_id: issuer_id for issuer_id in issuers})
    return [
        replace(issuer, predecessor_cik=int(predecessors[issuer.issuer_id]))
        if issuer.issuer_id in predecessors
        else issuer
        for issuer in issuers.values()
    ]


def resolve_missing_ciks(issuers: list[UniverseIssuer], ticker_index: dict[str, int]) -> list[UniverseIssuer]:
    return [
        issuer if issuer.cik is not None else replace(issuer, cik=ticker_index.get(issuer.ticker.replace(".", "-")))
        for issuer in issuers
    ]


def _batched_best_facts(
    connection: Any,
    ciks: list[int],
    *,
    plane: FactPlane,
    cutoff: datetime,
    priority: list[str],
    withdrawn: list[str],
) -> dict[int, tuple[str, datetime]]:
    if not ciks or not hasattr(connection, "execute"):
        return {}
    is_headcount = plane.table == _HEADCOUNT_TABLE
    withdrawn_clause = "and extractor <> all(%s::text[])" if withdrawn else ""
    params: tuple[Any, ...] = (ciks, cutoff, *([withdrawn] if withdrawn else []), priority)
    best_by_cik: dict[int, tuple[str, datetime]] = {}
    if is_headcount:
        cursor = connection.execute(
            f"""
            select {plane.issuer_column}, source, knowable_at, evidence_ref, period_end
            from {plane.table}
            where {plane.issuer_column} = any(%s) and knowable_at <= %s
            and source <> 'curated-10k-2025'
            {withdrawn_clause}
            order by {plane.issuer_column}, array_position(%s::text[], source) nulls last, knowable_at desc, id desc
            """,  # noqa: S608
            params,
        )
        rows = cursor.fetchall() if hasattr(cursor, "fetchall") else []
        for row in rows:
            cik_int = int(row[0])
            if cik_int in best_by_cik:
                continue
            source = str(row[1])
            knowable_at = row[2]
            if len(row) < 5 or is_eligible_headcount_row(
                knowable_at=knowable_at,
                source=source,
                evidence_ref=str(row[3]),
                period_end=row[4],
            ):
                best_by_cik[cik_int] = (source, knowable_at)
        return best_by_cik

    cursor = connection.execute(
        f"""
        select distinct on ({plane.issuer_column}) {plane.issuer_column}, source, knowable_at
        from {plane.table}
        where {plane.issuer_column} = any(%s) and knowable_at <= %s
        {withdrawn_clause}
        order by {plane.issuer_column}, array_position(%s::text[], source) nulls last, knowable_at desc, id desc
        """,  # noqa: S608
        params,
    )
    rows = cursor.fetchall() if hasattr(cursor, "fetchall") else []
    for row in rows:
        best_by_cik[int(row[0])] = (str(row[1]), row[2])
    return best_by_cik


def _batched_newer_annual_filings(
    connection: Any,
    fresh_candidates: dict[int, datetime],
    *,
    cutoff: datetime,
) -> set[int]:
    if not fresh_candidates or not hasattr(connection, "execute"):
        return set()
    ordered_ciks = sorted(fresh_candidates)
    filing_prefixes = [f"filing-document:CIK{cik:010d}:" for cik in ordered_ciks]
    companyfacts_ids = [f"companyfacts:CIK{cik:010d}" for cik in ordered_ciks]
    fact_knowable_ats = [fresh_candidates[cik] for cik in ordered_ciks]
    cursor = connection.execute(
        _BATCH_NEWER_ANNUAL_FILING_SQL,
        (ordered_ciks, filing_prefixes, companyfacts_ids, fact_knowable_ats, cutoff, cutoff),
    )
    rows = cursor.fetchall() if hasattr(cursor, "fetchall") else []
    return {int(row[0]) for row in rows if row and row[0] is not None}


def open_cells(
    connection: Any, issuers: list[UniverseIssuer], *, standard: MetricStandard, cutoff: datetime
) -> list[OpenCell]:
    if cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise ValueError("cutoff must be timezone-aware")
    if not issuers:
        return []
    stale_before = cutoff - timedelta(days=standard.max_age_days)
    plane = standard.plane
    priority = list(plane.reconciliation_policy.source_priority)
    withdrawn = list(plane.withdrawn_extractors)
    ciks = sorted({issuer.cik for issuer in issuers if issuer.cik is not None})
    best_by_cik = _batched_best_facts(
        connection,
        ciks,
        plane=plane,
        cutoff=cutoff,
        priority=priority,
        withdrawn=withdrawn,
    )
    fresh_candidates: dict[int, datetime] = {}
    for cik in ciks:
        fact = best_by_cik.get(cik)
        if fact is not None and fact[0] in standard.evidence_bearing_sources and fact[1] >= stale_before:
            fresh_candidates[cik] = fact[1]
    newer_filing_ciks = _batched_newer_annual_filings(connection, fresh_candidates, cutoff=cutoff)

    cells: list[OpenCell] = []
    for issuer in issuers:
        if issuer.cik is None:
            cells.append(OpenCell(issuer, "no_fact", None, None))
            continue
        fact = best_by_cik.get(issuer.cik)
        if fact is None:
            cells.append(OpenCell(issuer, "no_fact", None, None))
        elif fact[0] not in standard.evidence_bearing_sources:
            cells.append(OpenCell(issuer, "seed_only", fact[0], fact[1]))
        elif fact[1] < stale_before or issuer.cik in newer_filing_ciks:
            cells.append(OpenCell(issuer, "stale", fact[0], fact[1]))
    return cells


DeepeningReason = Literal["oracle_disagree", "v1_declined", "low_confidence", "missing_guidance"]
GUIDANCE_COOLDOWN_DAYS = 100
_GUIDANCE_FILING_FORMS: tuple[str, ...] = ("8-K", "8-K/A", "10-Q", "10-Q/A", "10-K", "10-K/A", "20-F")


def _utc_dt(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@dataclass(frozen=True)
class DeepeningCandidate:
    issuer: UniverseIssuer
    standard: str
    reason: DeepeningReason
    detail: str = ""
    confidence: Decimal | None = None


def deepening_cells(
    connection: Any,
    issuers: Sequence[UniverseIssuer],
    *,
    cutoff: datetime,
    confidence_threshold: Decimal = confidence_band_thresholds()[1],
    max_cells: int = 10,
) -> list[DeepeningCandidate]:
    """Identify uncertain or incomplete `(issuer, standard)` cells for escalated token deepening."""
    if cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise ValueError("cutoff must be timezone-aware")
    if max_cells <= 0 or not issuers:
        return []

    by_subject: dict[str, UniverseIssuer] = {}
    for iss in issuers:
        by_subject[iss.issuer_id] = iss
        if iss.listing_id:
            by_subject.setdefault(iss.listing_id, iss)
    by_cik = {iss.cik: iss for iss in issuers if iss.cik is not None}
    missing_guidance_issuers: list[UniverseIssuer] = []
    if has_table(connection, "staging.company_guidance_facts"):
        ciks = sorted(by_cik)
        fact_rows = safe_fetchall(
            connection,
            "select cik, max(knowable_at) from staging.company_guidance_facts "
            "where cik = any(%s) and knowable_at <= %s group by cik",
            (ciks, cutoff),
        )
        present_ciks: set[int] = set()
        latest_guidance_at: dict[int, datetime] = {}
        for row in fact_rows:
            if not row or row[0] is None:
                continue
            cik_val = int(row[0])
            present_ciks.add(cik_val)
            dt_val = _utc_dt(row[1]) if len(row) > 1 else None
            if dt_val is not None:
                latest_guidance_at[cik_val] = dt_val

        last_started_at: dict[int, datetime] = {}
        if has_table(connection, "staging.model_invocations"):
            from data_engine.sources.llm import COMPANY_GUIDANCE_TASK

            cooldown_since = cutoff - timedelta(days=GUIDANCE_COOLDOWN_DAYS)
            decided_rows = safe_fetchall(
                connection,
                "select subject_cik, max(started_at) as last_started, "
                "max(started_at) filter ("
                "  where prompt_sha256 = %s and coalesce(decision->>'outcome', '') in ('accepted', 'abstained')"
                ") as last_decided "
                "from staging.model_invocations "
                "where standard = 'company_guidance' and subject_cik = any(%s) and started_at >= %s "
                "group by subject_cik",
                (COMPANY_GUIDANCE_TASK.prompt_sha256, ciks, cooldown_since),
            )
            for row in decided_rows:
                if not row or row[0] is None:
                    continue
                cik_val = int(row[0])
                if len(row) == 1:
                    present_ciks.add(cik_val)
                    continue
                started_dt = _utc_dt(row[1])
                if started_dt is not None:
                    last_started_at[cik_val] = started_dt
                decided_dt = _utc_dt(row[2]) if len(row) > 2 else None
                if decided_dt is not None:
                    present_ciks.add(cik_val)
                    existing_dt = latest_guidance_at.get(cik_val)
                    if existing_dt is None or decided_dt > existing_dt:
                        latest_guidance_at[cik_val] = decided_dt

        if latest_guidance_at and has_table(connection, "raw.fetches"):
            cik_strings = sorted({s for c in ciks for s in (str(c), f"{c:010d}")})
            fetch_rows = safe_fetchall(
                connection,
                "select metadata->>'cik', max(source_published_at) "
                "from raw.fetches "
                "where source = 'sec' and source_published_at <= %s "
                "  and coalesce(metadata->>'form', '') = any(%s) "
                "  and (metadata->>'cik') = any(%s) "
                "group by metadata->>'cik'",
                (cutoff, list(_GUIDANCE_FILING_FORMS), cik_strings),
            )
            for row in fetch_rows:
                if not row or len(row) < 2 or not row[0]:
                    continue
                raw_cik = str(row[0]).strip()
                if not raw_cik.isdigit():
                    continue
                cik_val = int(raw_cik)
                filing_dt = _utc_dt(row[1])
                recorded_dt = latest_guidance_at.get(cik_val)
                if filing_dt is not None and recorded_dt is not None and filing_dt > recorded_dt:
                    present_ciks.discard(cik_val)

        missing_guidance_issuers = sorted(
            (by_cik[cik_int] for cik_int in ciks if cik_int not in present_ciks),
            key=lambda iss: (
                last_started_at.get(iss.cik) is not None if iss.cik is not None else False,
                last_started_at.get(iss.cik) or datetime.min.replace(tzinfo=UTC)
                if iss.cik is not None
                else datetime.min.replace(tzinfo=UTC),
                iss.cik or 0,
            ),
        )

    guidance_quota = (
        min(len(missing_guidance_issuers), max(1, max_cells // 4))
        if (max_cells >= 2 and missing_guidance_issuers)
        else 0
    )
    non_guidance_cap = max_cells - guidance_quota
    candidates: list[DeepeningCandidate] = []
    overflow_non_guidance: list[DeepeningCandidate] = []
    seen: set[tuple[str, str]] = set()

    def _add(
        issuer: UniverseIssuer | None,
        standard: str,
        reason: DeepeningReason,
        detail: str = "",
        conf: Decimal | None = None,
        *,
        limit: int = max_cells,
        overflow: list[DeepeningCandidate] | None = None,
    ) -> None:
        if issuer is None or issuer.cik is None:
            return
        key = (issuer.issuer_id, standard)
        if key in seen:
            return
        cand = DeepeningCandidate(issuer=issuer, standard=standard, reason=reason, detail=detail, confidence=conf)
        if len(candidates) >= limit:
            if overflow is not None:
                overflow.append(cand)
            return
        seen.add(key)
        candidates.append(cand)

    if has_table(connection, "mart.oracle_outcomes"):
        rows = safe_fetchall(
            connection,
            "select o.subject_id, coalesce(o.field, 'employees_total'), o.oracle_kind "
            "from mart.oracle_outcomes o "
            "where o.result = 'disagree' and o.compared_at <= %s "
            "order by o.compared_at desc limit %s",
            (cutoff, max_cells * 3),
        )
        for subject_id, field_name, oracle_kind in rows:
            raw_field = str(field_name or "employees_total")
            std = "employees_total" if raw_field in ("headcount", "employees_total") else raw_field
            _add(
                by_subject.get(str(subject_id)),
                std,
                "oracle_disagree",
                f"oracle_kind={oracle_kind}",
                limit=non_guidance_cap,
                overflow=overflow_non_guidance,
            )

    if len(candidates) < max_cells and has_table(connection, "staging.model_invocations"):
        rows = safe_fetchall(
            connection,
            "select distinct on (subject_cik, standard) subject_cik, standard, model, accession "
            "from staging.model_invocations "
            "where subject_cik is not null and completed_at <= %s "
            "and coalesce(request->'thinking'->>'type', 'disabled') = 'disabled' "
            "and ("
            "  (decision ? 'value' and decision->'value' = 'null'::jsonb) "
            "  or (decision ? 'partners' and jsonb_array_length(coalesce(decision->'partners', '[]'::jsonb)) = 0)"
            ") "
            "and not exists ("
            "  select 1 from staging.model_invocations v2 "
            "  where v2.subject_cik = staging.model_invocations.subject_cik "
            "    and v2.standard = staging.model_invocations.standard "
            "    and coalesce(v2.request->'thinking'->>'type', 'disabled') = 'enabled'"
            ") "
            "order by subject_cik, standard, id desc limit %s",
            (cutoff, max_cells * 3),
        )
        for cik_val, std, model_name, accession in rows:
            matched_iss = by_cik.get(int(cik_val)) if cik_val is not None else None
            _add(
                matched_iss,
                str(std or "employees_total"),
                "v1_declined",
                f"model={model_name} accession={accession}",
                limit=non_guidance_cap,
                overflow=overflow_non_guidance,
            )

    if has_table(connection, "mart.cell_confidence"):
        rows = safe_fetchall(
            connection,
            "select subject_id, metric, confidence "
            "from mart.cell_confidence "
            "where confidence < %s and recorded_at <= %s "
            "order by confidence asc, recorded_at desc limit %s",
            (confidence_threshold, cutoff, max_cells * 3),
        )
        for subject_id, metric_name, conf_val in rows:
            raw_std = str(metric_name or "supply_chain")
            std = "employees_total" if raw_std in ("headcount", "employees_total") else raw_std
            conf_dec = Decimal(str(conf_val)) if conf_val is not None else None
            _add(
                by_subject.get(str(subject_id)),
                std,
                "low_confidence",
                f"metric={raw_std}",
                conf_dec,
                limit=non_guidance_cap,
                overflow=overflow_non_guidance,
            )

    for iss in missing_guidance_issuers:
        if len(candidates) >= max_cells:
            break
        _add(iss, "company_guidance", "missing_guidance", "no guidance fact at cutoff")

    for cand in overflow_non_guidance:
        if len(candidates) >= max_cells:
            break
        key = (cand.issuer.issuer_id, cand.standard)
        if key not in seen:
            seen.add(key)
            candidates.append(cand)

    return candidates[:max_cells]
