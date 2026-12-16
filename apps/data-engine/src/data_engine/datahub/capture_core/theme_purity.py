"""Materialize module-6 theme-purity rows for a governed run."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from factors.base.theme_purity import ThemePurity, ThemeSegment, theme_purity
from factors.shared.extraction import GROSS_PARTITION_RULES, RULE_MODEL_NO_ANSWER, RULE_NO_DESCRIPTION
from psycopg import Connection
from truealpha_contracts.execution import AvailabilityStatus, InputEvidenceStatus

from data_engine.contracts.standards import STANDARDS
from data_engine.contracts.theme_purity import THEMES, ThemeDefinition
from data_engine.datahub._helpers import calibrated_confidence_for, has_table, safe_case_id_part, safe_fetchall
from data_engine.datahub.canonical_issuer import expand_issuer_alias_ids, is_canonical_issuer_id
from data_engine.datahub.capture_core.status_dimensions import coverage_status_dimensions
from data_engine.datahub.primary_listing import choose_primary_listings
from data_engine.sources import llm

_PARTITION_SQL = """
with vintage as (
    select distinct on (cik) cik, partition_id, knowable_at, period_end,
           partition_total, partition_residual
    from staging.issuer_segment_revenue_facts
    where knowable_at <= %(cutoff)s
      and extractor <> all(%(withdrawn)s::text[])
      and (%(ciks)s::integer[] is null or cik = any(%(ciks)s::integer[]))
    order by cik, knowable_at desc, id desc
)
select v.cik, v.partition_id, v.period_end, v.partition_total, v.partition_residual,
       f.segment_name, f.segment_revenue, f.extractor, f.confidence, f.evidence_ref
from vintage v
join staging.issuer_segment_revenue_facts f
  on f.partition_id = v.partition_id
order by v.cik, f.segment_revenue desc, f.segment_name
"""

_MEMBERS_SQL = """
select distinct m.issuer_id, v.source_record_id
from staging.core_snapshots s
join staging.core_snapshot_members m using (snapshot_id)
cross join lateral unnest(m.observation_ids) as consumed(observation_id)
join staging.capture_normalized_observations n
  on n.observation_id = consumed.observation_id and n.semantic_type = 'financial-fact'
join raw.capture_source_vintages v
  on v.source_vintage_id = n.source_vintage_id
where s.run_id = %(run_id)s
  and v.source_record_id like 'companyfacts:CIK%%'
"""

_ALL_SNAPSHOT_MEMBERS_SQL = """
select distinct m.issuer_id
from staging.core_snapshots s
join staging.core_snapshot_members m using (snapshot_id)
where s.run_id = %(run_id)s
order by m.issuer_id
"""

_SINGLE_SEGMENT_MARKER = "single_segment_statement="
_SINGLE_SEGMENT_RULES = "rule:single-segment:"
NO_DESCRIPTION = "no_description"
NO_DESCRIPTION_EXTRACTOR = RULE_NO_DESCRIPTION
#: The model gave no answer for the partition (status 0 or 5xx). The row is refused and names the cause.
#: The next run replaces it: the lane fails, and a failed lane makes the head reports recompute (#1816).
NO_ANSWER = "model_no_answer"
NO_ANSWER_EXTRACTOR = RULE_MODEL_NO_ANSWER
NO_SEGMENT_PARTITION = "no_segment_partition"
NO_IXBRL_SEGMENT_TAGS = "no_ixbrl_segment_tags"
STALE_PERIOD = "stale_period"

_INSERT_SQL = """
insert into mart.issuer_theme_purity
    (run_id, issuer_id, cik, theme_id, theme, definition_version, definition_sha256, cutoff,
     period_end, partition_id, theme_share, consolidated_revenue, in_theme_revenue,
     out_of_theme_revenue, unclassified_revenue, partition_residual, segments, confidence,
     reason_codes, extractor, availability_status, source_evidence_status)
values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
on conflict (run_id, issuer_id, theme_id) do update set
    cik = excluded.cik,
    theme = excluded.theme,
    definition_version = excluded.definition_version,
    definition_sha256 = excluded.definition_sha256,
    cutoff = excluded.cutoff,
    period_end = excluded.period_end,
    partition_id = excluded.partition_id,
    theme_share = excluded.theme_share,
    consolidated_revenue = excluded.consolidated_revenue,
    in_theme_revenue = excluded.in_theme_revenue,
    out_of_theme_revenue = excluded.out_of_theme_revenue,
    unclassified_revenue = excluded.unclassified_revenue,
    partition_residual = excluded.partition_residual,
    segments = excluded.segments,
    confidence = excluded.confidence,
    reason_codes = excluded.reason_codes,
    extractor = excluded.extractor,
    availability_status = excluded.availability_status,
    source_evidence_status = excluded.source_evidence_status
"""


@dataclass(frozen=True)
class IssuerPartition:
    cik: int
    partition_id: str
    period_end: Any
    consolidated_revenue: Decimal
    partition_residual: Decimal
    parts: tuple[tuple[str, Decimal], ...]
    descriptions: tuple[str, ...]
    accession: str
    extraction_confidence: Decimal
    extractor: str = ""
    stale_partition: bool = False
    latest_revenue_period_end: date | None = None

    @property
    def issuer_id(self) -> str:
        return f"issuer:cik:{self.cik:010d}"


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if len(text) >= 10:
            try:
                return date.fromisoformat(text[:10])
            except ValueError:
                return None
    return None


def _latest_revenue_periods_by_cik(
    connection: Connection[Any],
    *,
    ciks: Collection[int],
    cutoff: datetime,
) -> dict[int, date]:
    if not ciks or not (
        has_table(connection, "staging.capture_observation_payloads")
        and has_table(connection, "staging.capture_normalized_observations")
    ):
        return {}
    cik_strs = [f"{int(cik):010d}" for cik in sorted(set(ciks))]
    has_identity = has_table(connection, "mart.entity_identity")
    identity_unions = (
        """
        union
        select distinct lpad(btrim(ei.cik), 10, '0') as cik_pad, ei.entity_id::text as alias_id
        from mart.entity_identity ei
        where lpad(btrim(ei.cik), 10, '0') = any(%(ciks)s::text[])
        union
        select distinct lpad(btrim(ei.cik), 10, '0') as cik_pad, ei.legacy_id as alias_id
        from mart.entity_identity ei
        where lpad(btrim(ei.cik), 10, '0') = any(%(ciks)s::text[])
          and ei.legacy_id is not null
        """
        if has_identity
        else ""
    )
    rows = safe_fetchall(
        connection,
        f"""
        with target_ciks as (
            select unnest(%(ciks)s::text[]) as cik_pad
        ),
        candidate_issuers as (
            select distinct t.cik_pad, ('issuer:cik:' || t.cik_pad) as alias_id
            from target_ciks t
            {identity_unions}
        )
        select ci.cik_pad::integer as cik,
               max((p.normalized_payload ->> 'revenue_period_end')::date) as latest_revenue_period_end
        from candidate_issuers ci
        join staging.capture_observation_payloads p
          on (p.normalized_payload ->> 'issuer_id') = ci.alias_id
        join staging.capture_normalized_observations o
          on o.observation_id = p.observation_id
        where o.semantic_type = 'financial-fact'
          and o.knowable_at <= %(cutoff)s
          and (p.normalized_payload ->> 'revenue_period_end') ~ '^\\d{{4}}-\\d{{2}}-\\d{{2}}$'
        group by ci.cik_pad
        """,
        {"ciks": cik_strs, "cutoff": cutoff},
    )
    out: dict[int, date] = {}
    for row in rows:
        if not row or row[0] is None:
            continue
        parsed = _as_date(row[1])
        if parsed is not None:
            out[int(row[0])] = parsed
    return out


def load_partitions(
    connection: Connection[Any], *, cutoff: datetime, ciks: Collection[int] | None = None
) -> tuple[IssuerPartition, ...]:
    withdrawn = list(STANDARDS["segment_revenue"].plane.withdrawn_extractors)
    rows = connection.execute(
        _PARTITION_SQL,
        {"cutoff": cutoff, "withdrawn": withdrawn, "ciks": None if ciks is None else sorted(ciks)},
    ).fetchall()
    grouped: dict[int, list[Any]] = {}
    meta: dict[int, tuple[Any, ...]] = {}
    for cik, partition_id, period_end, total, residual, name, revenue, extractor, confidence, evidence in rows:
        key = int(cik)
        meta.setdefault(
            key, (str(partition_id), period_end, total, residual, confidence, str(evidence), str(extractor))
        )
        grouped.setdefault(key, []).append((str(name), Decimal(str(revenue))))
    raw_partitions = tuple(
        IssuerPartition(
            cik=cik,
            partition_id=partition_id,
            period_end=period_end,
            consolidated_revenue=Decimal(str(total)),
            partition_residual=Decimal(str(residual)),
            parts=tuple(parts),
            descriptions=_descriptions_for(parts, evidence),
            accession=_accession_of(evidence),
            extraction_confidence=Decimal(str(confidence)),
            extractor=extractor,
        )
        for cik, parts in grouped.items()
        for partition_id, period_end, total, residual, confidence, evidence, extractor in (meta[cik],)
    )
    enriched = _enrich_partition_descriptions(connection, raw_partitions)
    latest_rev_by_cik = _latest_revenue_periods_by_cik(
        connection,
        ciks=[p.cik for p in enriched],
        cutoff=cutoff,
    )
    if not latest_rev_by_cik:
        return enriched
    flagged: list[IssuerPartition] = []
    for p in enriched:
        part_end = _as_date(p.period_end)
        latest_rev = latest_rev_by_cik.get(p.cik)
        if part_end is not None and latest_rev is not None and part_end < latest_rev:
            flagged.append(replace(p, stale_partition=True, latest_revenue_period_end=latest_rev))
        else:
            flagged.append(p)
    return tuple(flagged)


def governed_members(connection: Connection[Any], *, run_id: str) -> dict[int, str]:
    claims: dict[int, set[str]] = {}
    for issuer_id, record_id in connection.execute(_MEMBERS_SQL, {"run_id": run_id}).fetchall():
        digits = str(record_id).removeprefix("companyfacts:CIK")
        if digits.isdigit():
            claims.setdefault(int(digits), set()).add(str(issuer_id))
    return {cik: next(iter(issuers)) for cik, issuers in claims.items() if len(issuers) == 1}


def _snapshot_member_ids(connection: Connection[Any], *, run_id: str) -> tuple[str, ...]:
    """Return every distinct issuer_id in the governed capture snapshot."""
    rows = connection.execute(_ALL_SNAPSHOT_MEMBERS_SQL, {"run_id": run_id}).fetchall()
    return tuple(str(row[0]) for row in rows if row and row[0])


_SEGMENT_DESCRIPTIONS_MARKER = "segment_descriptions="


def _descriptions_for(parts: list[tuple[str, Decimal]], evidence_ref: str) -> tuple[str, ...]:
    marker = evidence_ref.find(_SINGLE_SEGMENT_MARKER)
    if len(parts) == 1 and marker != -1:
        statement = evidence_ref[marker + len(_SINGLE_SEGMENT_MARKER) :].strip()
        if statement:
            return (statement,)
    desc_idx = evidence_ref.find(_SEGMENT_DESCRIPTIONS_MARKER)
    if desc_idx != -1:
        raw_json = evidence_ref[desc_idx + len(_SEGMENT_DESCRIPTIONS_MARKER) :].strip()
        try:
            parsed, _ = json.JSONDecoder().raw_decode(raw_json)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            return tuple(f"{name}: {str(parsed[name]).strip()}" if parsed.get(name) else name for name, _ in parts)
    return tuple(name for name, _ in parts)


def _segment_excerpt(filing_text: str, segment_name: str) -> str | None:
    needle = re.sub(r"[^a-z0-9]+", " ", segment_name.lower()).strip()
    if not needle or len(needle) < 3:
        return None
    pattern = re.compile(rf"(?i)\b{re.escape(segment_name)}\b[^.]{{15,240}}\.")
    for match in pattern.finditer(filing_text):
        snippet = " ".join(match.group(0).split())
        if len(snippet) > len(segment_name) + 18:
            return f"{segment_name}: {snippet[:220]}"
    return None


def _enrich_partition_descriptions(
    connection: Connection[Any], partitions: tuple[IssuerPartition, ...]
) -> tuple[IssuerPartition, ...]:
    needs_enrichment = [
        p for p in partitions if len(p.parts) > 1 and p.descriptions == tuple(name for name, _ in p.parts)
    ]
    if not needs_enrichment or not has_table(connection, "raw.fetches"):
        return partitions
    try:
        from data_engine.datahub.standards.filing_extraction import filing_plain_text
        from data_engine.raw_store import get_payload
    except Exception:  # noqa: BLE001
        return partitions

    accessions = sorted({p.accession for p in needs_enrichment if p.accession})
    if not accessions:
        return partitions
    rows = connection.execute(
        "select id, metadata, object_uri from raw.fetches "
        "where source = 'sec' and metadata->>'accession' = any(%s) "
        "and coalesce(metadata->>'form', '10-K') in ('10-K', '10-K/A', '20-F', '20-F/A') "
        "order by id desc",
        (accessions,),
    ).fetchall()
    text_by_accession: dict[str, str] = {}
    for fetch_id, metadata, object_uri in rows:
        meta = metadata if isinstance(metadata, dict) else {}
        acc = str(meta.get("accession") or "")
        if not acc or acc in text_by_accession:
            continue
        if isinstance(plain := meta.get("plain_text"), str) and plain:
            text_by_accession[acc] = plain
        elif isinstance(object_uri, str) and object_uri and isinstance(fetch_id, int):
            try:
                text_by_accession[acc] = str(filing_plain_text(get_payload(connection, fetch_id)))
            except Exception:  # noqa: BLE001
                continue

    enriched: list[IssuerPartition] = []
    for p in partitions:
        if (
            len(p.parts) > 1
            and p.descriptions == tuple(name for name, _ in p.parts)
            and p.accession in text_by_accession
        ):
            filing_text = text_by_accession[p.accession]
            new_descs = tuple(_segment_excerpt(filing_text, name) or name for name, _ in p.parts)
            enriched.append(replace(p, descriptions=new_descs))
        else:
            enriched.append(p)
    return tuple(enriched)


def undescribed(partition: IssuerPartition) -> bool:
    return (
        partition.extractor.startswith(_SINGLE_SEGMENT_RULES)
        and len(partition.parts) == 1
        and partition.descriptions == (partition.parts[0][0],)
    )


def _accession_of(evidence_ref: str) -> str:
    for token in evidence_ref.split():
        if token.startswith("accession="):
            return token.removeprefix("accession=")
    return evidence_ref[:64]


def _status_dimensions(
    purity: ThemePurity, _definition: ThemeDefinition, *, stale_partition: bool = False
) -> tuple[AvailabilityStatus, InputEvidenceStatus]:
    availability, evidence = coverage_status_dimensions(
        value_present=purity.result.value is not None,
        confidence=purity.result.confidence,
        fully_evidenced=purity.unclassified_revenue == 0 and purity.partition_residual == 0,
    )
    if stale_partition and purity.result.value is not None:
        return (AvailabilityStatus.STALE, InputEvidenceStatus.DEGRADED)
    return (availability, evidence)


def _refused(
    partition: IssuerPartition,
    definition: ThemeDefinition,
    *,
    cutoff: datetime,
    subject_id: str | None,
    flag: str,
    extractor: str,
) -> tuple[ThemePurity, str]:
    """A row that classifies no segment: the cause is its first flag, the extractor says who refused."""
    refused = theme_purity(
        [ThemeSegment(segment_name=name, revenue=revenue, in_theme=None) for name, revenue in partition.parts],
        entity_id=subject_id or partition.issuer_id,
        theme=definition.theme,
        as_of=cutoff,
        consolidated_revenue=partition.consolidated_revenue,
        partition_residual=partition.partition_residual,
        confidence=partition.extraction_confidence,
        minimum_classified_share=definition.minimum_classified_share,
        gross_segments=partition.extractor in GROSS_PARTITION_RULES,
    )
    flagged = refused.result.model_copy(update={"flags": [flag, *refused.result.flags]})
    return replace(refused, result=flagged), extractor


def compute_for_theme(
    connection: Connection[Any],
    partition: IssuerPartition,
    definition: ThemeDefinition,
    *,
    cutoff: datetime,
    subject_id: str | None = None,
    ticker: str | None = None,
    persist_invocations: bool = True,
) -> tuple[ThemePurity, str]:
    if undescribed(partition):
        return _refused(
            partition,
            definition,
            cutoff=cutoff,
            subject_id=subject_id,
            flag=NO_DESCRIPTION,
            extractor=NO_DESCRIPTION_EXTRACTOR,
        )
    canonical_ticker = ticker.strip().upper().replace("-", ".") if ticker else None
    try:
        classification = llm.classify_segments(
            connection,
            cik=partition.cik,
            accession=partition.accession,
            issuer_label=f"{canonical_ticker} ({partition.issuer_id})" if canonical_ticker else partition.issuer_id,
            theme=definition.theme,
            inclusion=definition.inclusion,
            segments=list(partition.descriptions),
            caller="theme-purity",
            persist=persist_invocations,
        )
    except llm.ModelHTTPError as error:
        if not error.no_answer:
            raise
        return _refused(
            partition, definition, cutoff=cutoff, subject_id=subject_id, flag=NO_ANSWER, extractor=NO_ANSWER_EXTRACTOR
        )
    segments = [
        ThemeSegment(segment_name=name, revenue=revenue, in_theme=verdict)
        for (name, revenue), verdict in zip(partition.parts, classification.verdicts, strict=True)
    ]
    confidence = min(
        partition.extraction_confidence,
        calibrated_confidence_for(
            "segment-revenue-confidence:v1",
            classification.extractor,
            case_id=(
                f"theme:{safe_case_id_part(definition.theme_id, 'theme')}:"
                f"{safe_case_id_part(partition.issuer_id, 'issuer')}:"
                f"{safe_case_id_part(partition.accession, 'accession')}"
            ),
            evidence_id=f"accession:{partition.accession}",
        ),
    )
    purity = theme_purity(
        segments,
        entity_id=subject_id or partition.issuer_id,
        theme=definition.theme,
        as_of=cutoff,
        consolidated_revenue=partition.consolidated_revenue,
        partition_residual=partition.partition_residual,
        confidence=confidence,
        minimum_classified_share=definition.minimum_classified_share,
        gross_segments=partition.extractor in GROSS_PARTITION_RULES,
    )
    if partition.stale_partition and STALE_PERIOD not in purity.result.flags:
        purity = replace(
            purity,
            result=purity.result.model_copy(update={"flags": [*purity.result.flags, STALE_PERIOD]}),
        )
    return purity, classification.extractor


def _resolve_member_tickers(
    connection: Connection[Any],
    partitions: tuple[IssuerPartition, ...],
    members: Mapping[int, str],
    *,
    tickers: Mapping[str, str] | None,
    known_at: datetime,
) -> dict[str, str]:
    if not partitions:
        return {}
    provided = {k: v for k, v in (tickers or {}).items() if v}
    resolved: dict[str, str] = {}
    unresolved_uuids: dict[str, str] = {}
    for partition in partitions:
        subject_id = members[partition.cik]
        if subject_id in provided:
            resolved[subject_id] = provided[subject_id]
        elif partition.issuer_id in provided:
            resolved[subject_id] = provided[partition.issuer_id]
        elif is_canonical_issuer_id(subject_id):
            unresolved_uuids[subject_id] = subject_id

    if unresolved_uuids:
        if provided:
            expanded = expand_issuer_alias_ids(connection, unresolved_uuids)
            named = {
                subject_id: sorted({provided[alias] for alias in aliases if alias in provided})
                for subject_id, aliases in expanded.items()
            }
            chosen = choose_primary_listings(connection, {k: v for k, v in named.items() if v}, known_at=known_at)
            resolved.update({subject_id: ticker for subject_id, ticker in chosen.items() if ticker is not None})

        still_missing = [uid for uid in unresolved_uuids if uid not in resolved]
        if still_missing:
            rows = connection.execute(
                """
                select entity_id::text, current_ticker
                from mart.entity_identity
                where entity_id = any(%s::uuid[])
                  and current_ticker is not null
                """,
                (still_missing,),
            ).fetchall()
            for entity_id, current_ticker in rows:
                if current_ticker:
                    resolved[str(entity_id)] = str(current_ticker)
    return resolved


def _visited_refused_ciks(
    connection: Connection[Any],
    *,
    ciks: Sequence[int],
    cutoff: datetime,
) -> set[int]:
    """Identify CIKs that standard backfill visited and refused as untagged (`no_ixbrl_segment_tags`)."""
    refused: set[int] = set()
    if ciks and has_table(connection, "staging.model_invocations"):
        rows = safe_fetchall(
            connection,
            "select distinct subject_cik from staging.model_invocations "
            "where standard = 'segment_revenue' and subject_cik = any(%s) and started_at <= %s",
            (list(ciks), cutoff),
        )
        for row in rows:
            if row and row[0] is not None:
                refused.add(int(row[0]))
    if has_table(connection, "staging.ingestion_health_log"):
        note_rows = safe_fetchall(
            connection,
            "select note from staging.ingestion_health_log "
            "where source = 'standard-backfill' and metric like 'segment_revenue:%%:backfill:open_cells' "
            "and logged_at <= %s and note is not null order by logged_at desc, id desc limit 20",
            (cutoff,),
        )
        for row in note_rows:
            if not row or not row[0]:
                continue
            try:
                payload = json.loads(str(row[0]))
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            for raw_cik in payload.get("refused_ciks") or ():
                if isinstance(raw_cik, int):
                    refused.add(raw_cik)
                elif isinstance(raw_cik, str) and raw_cik.isdigit():
                    refused.add(int(raw_cik))
    return refused


def materialize_theme_purity(
    connection: Connection[Any],
    *,
    run_id: str,
    cutoff: datetime,
    themes: tuple[ThemeDefinition, ...] = tuple(THEMES.values()),
    tickers: Mapping[str, str] | None = None,
    persist_invocations: bool = True,
    checkpoint: Callable[[], None] | None = None,
) -> tuple[ThemePurity, ...]:
    """Write one row for each issuer and theme.

    The rows are written together, after every issuer is classified, so a reader never sees a part of
    a run. `checkpoint` runs after each issuer is classified. The lane passes the commit of its
    connection: a run that the runtime bound stops keeps the model answers of the issuers it
    finished, and the next run replays them with no model call (#1816).
    """
    connection.execute(
        "delete from mart.issuer_theme_purity where run_id = %s and extractor = 'lane:unvisited:v1'",
        (run_id,),
    )
    members = governed_members(connection, run_id=run_id)
    partitions = load_partitions(connection, cutoff=cutoff, ciks=members.keys())
    resolved_tickers = _resolve_member_tickers(connection, partitions, members, tickers=tickers, known_at=cutoff)
    computed: list[tuple[IssuerPartition, ThemeDefinition, str, ThemePurity, str]] = []
    for partition in partitions:
        subject_id = members[partition.cik]
        for definition in themes:
            purity, extractor = compute_for_theme(
                connection,
                partition,
                definition,
                cutoff=cutoff,
                subject_id=subject_id,
                ticker=resolved_tickers.get(subject_id),
                persist_invocations=persist_invocations,
            )
            computed.append((partition, definition, subject_id, purity, extractor))
        if checkpoint is not None:
            checkpoint()
    written_subjects: set[str] = set()
    for partition, definition, subject_id, purity, extractor in computed:
        written_subjects.add(subject_id)
        availability, evidence = _status_dimensions(purity, definition, stale_partition=partition.stale_partition)
        connection.execute(
            _INSERT_SQL,
            (
                run_id,
                subject_id,
                partition.cik,
                definition.theme_id,
                definition.theme,
                definition.factor_version,
                definition.content_sha256,
                cutoff,
                partition.period_end,
                partition.partition_id,
                purity.result.value,
                purity.consolidated_revenue,
                purity.in_theme_revenue,
                purity.out_of_theme_revenue,
                purity.unclassified_revenue,
                purity.partition_residual,
                purity.segments,
                purity.result.confidence,
                list(purity.result.flags),
                extractor,
                availability.value,
                evidence.value,
            ),
        )
    all_members = set(_snapshot_member_ids(connection, run_id=run_id)) | set(members.values())
    subject_to_cik = {issuer_id: cik for cik, issuer_id in members.items()}
    unpartitioned = sorted(all_members - written_subjects)
    missing_ciks = sorted({subject_to_cik[sid] for sid in unpartitioned if sid in subject_to_cik})
    refused_ciks = _visited_refused_ciks(connection, ciks=missing_ciks, cutoff=cutoff) if unpartitioned else set()
    for subject_id in unpartitioned:
        cik = subject_to_cik.get(subject_id)
        reason_code = NO_IXBRL_SEGMENT_TAGS if cik is not None and cik in refused_ciks else NO_SEGMENT_PARTITION
        for definition in themes:
            connection.execute(
                _INSERT_SQL,
                (
                    run_id,
                    subject_id,
                    None,
                    definition.theme_id,
                    definition.theme,
                    definition.factor_version,
                    definition.content_sha256,
                    cutoff,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    0,
                    Decimal("0"),
                    [reason_code],
                    "lane:unvisited:v1",
                    AvailabilityStatus.UNAVAILABLE.value,
                    InputEvidenceStatus.DEGRADED.value,
                ),
            )
    return tuple(purity for *_, purity, _extractor in computed)


def _short_id(entity_id: str) -> str:
    return entity_id.removeprefix("issuer:cik:") if entity_id.startswith("issuer:cik:") else entity_id[:8]


def summary_line(rows: tuple[ThemePurity, ...]) -> str:
    if not rows:
        return "theme purity: no issuer has a segment partition at this cutoff"
    published = [r for r in rows if r.result.value is not None]
    parts = [
        f"{_short_id(r.entity_id)}/{r.theme}={r.result.value:.4f}"
        for r in sorted(published, key=lambda r: r.result.value or Decimal(0), reverse=True)[:5]
    ]
    return f"theme purity: {len(published)}/{len(rows)} published" + (
        f"; top {', '.join(parts)}" if parts else "; all refused"
    )
