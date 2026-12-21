"""Month-end multi-cutoff history runner for standard backfills (#1137)."""

from __future__ import annotations

import calendar
import hashlib
import json
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from truealpha_contracts.ports import RawObjectStore

from data_engine.datahub.standards.backfill import (
    FAILED_STATUSES,
    HEALTH_LOG_SOURCE,
    UNASKED_STATUSES,
    BackfillReport,
    resolve_issuers,
    run_standard_backfill,
)
from data_engine.datahub.standards.planner import UniverseIssuer
from data_engine.sources.gateway import SourceGateway

MAX_HISTORY_MONTHS = 120
#: Cells whose answer can differ on a second try. A declined cell replays the stored answer and is not retried.
TRANSIENT_STATUSES = frozenset({"error", "deferred_capacity"})


class HistoryFailure(RuntimeError):
    """Raised when at least one open cell was attempted and every attempt failed."""


def month_end_cutoffs(tick: datetime, months: int) -> list[datetime]:
    if tick.tzinfo is None or tick.utcoffset() is None:
        raise ValueError("tick must be timezone-aware")
    if not 1 <= months <= MAX_HISTORY_MONTHS:
        raise ValueError(f"months must be between 1 and {MAX_HISTORY_MONTHS}, got {months}")
    tick = tick.astimezone(UTC)
    year, month = tick.year, tick.month
    cutoffs: list[datetime] = []
    while len(cutoffs) < months:
        cutoff = datetime(year, month, calendar.monthrange(year, month)[1], 23, 59, 59, tzinfo=UTC)
        if cutoff <= tick:
            cutoffs.append(cutoff)
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    cutoffs.reverse()
    return cutoffs


@dataclass(frozen=True)
class Watermark:
    """What the last successful history run of one `(standard, universe)` covered (#2158)."""

    recorded_through: datetime
    months: int
    last_cutoff: datetime
    issuers_sha: str
    retry_cutoffs: frozenset[datetime]


def done_metric(standard: str, universe: str) -> str:
    return f"{standard}:{universe}:history:done"


def issuers_digest(issuers: Sequence[UniverseIssuer]) -> str:
    rows = sorted((i.issuer_id, i.cik or 0, i.predecessor_cik or 0) for i in issuers)
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def read_watermark(connection: Any, standard: str, universe: str) -> Watermark | None:
    row = connection.execute(
        "select note from staging.ingestion_health_log "
        "where source = %s and metric = %s and note is not null order by logged_at desc, id desc limit 1",
        (HEALTH_LOG_SOURCE, done_metric(standard, universe)),
    ).fetchone()
    if not row or not row[0]:
        return None
    try:
        note = json.loads(str(row[0]))
        through, last = _parse_time(note["recorded_through"]), _parse_time(note["last_cutoff"])
        retry = {_parse_time(v) for v in note["retry_cutoffs"]}
        months, digest = int(note["months"]), str(note["issuers_sha"])
    except (KeyError, TypeError, ValueError):
        return None
    if through is None or last is None or None in retry:
        return None
    return Watermark(through, months, last, digest, frozenset(t for t in retry if t is not None))


def write_watermark(connection: Any, standard: str, universe: str, mark: Watermark, *, scanned: int) -> None:
    note = json.dumps(
        {
            "recorded_through": mark.recorded_through.isoformat(),
            "months": mark.months,
            "last_cutoff": mark.last_cutoff.isoformat(),
            "issuers_sha": mark.issuers_sha,
            "retry_cutoffs": sorted(t.isoformat() for t in mark.retry_cutoffs),
        },
        sort_keys=True,
    )
    connection.execute(
        "insert into staging.ingestion_health_log (source, metric, value, note) values (%s, %s, %s, %s)",
        (HEALTH_LOG_SOURCE, done_metric(standard, universe), scanned, note),
    )


_NEW_FILING_SQL = """
select min(coalesce(source_published_at, '-infinity'::timestamptz))
from raw.fetches
where source = 'sec' and recorded_at > %s
  and substring(source_record_id from '^filing-document:CIK[^:]+:') = any(%s::text[])
  and coalesce(metadata->>'form', '10-K') in ('10-K', '20-F')
"""

_NEW_COMPANYFACTS_SQL = """
select min(o.knowable_at)
from raw.capture_source_vintages v
join staging.capture_normalized_observations o on o.source_vintage_id = v.source_vintage_id
join staging.capture_observation_payloads p on p.observation_id = o.observation_id
where v.source_record_id = any(%s::text[]) and o.recorded_at > %s
  and o.semantic_type = 'financial-fact'
  and p.normalized_payload->'vintage'->'revenue'->>'form' in ('10-K', '20-F')
  and not exists (
    select 1 from staging.capture_normalized_observations seen
    where seen.subject_id = o.subject_id and seen.semantic_type = o.semantic_type
      and seen.normalized_payload_sha256 = o.normalized_payload_sha256 and seen.recorded_at <= %s
  )
"""


def earliest_new_input(connection: Any, issuers: Sequence[UniverseIssuer], *, since: datetime) -> datetime | None:
    """The smallest time key of an annual-filing input recorded after `since` for these issuers.

    A new input row with key `t` can open cells at cutoffs `>= t` only; a new fact never opens one.
    A `companyfacts` observation whose content was already recorded before `since` is the daily refresh of
    the same data and does not count."""
    ciks = sorted({c for i in issuers for c in (i.cik, i.predecessor_cik) if c is not None})
    if not ciks:
        return None
    prefixes = [f"filing-document:CIK{cik:010d}:" for cik in ciks]
    companyfacts = [f"companyfacts:CIK{cik:010d}" for cik in ciks]
    keys = [
        row[0]
        for row in (
            connection.execute(_NEW_FILING_SQL, (since, prefixes)).fetchone(),
            connection.execute(_NEW_COMPANYFACTS_SQL, (companyfacts, since, since)).fetchone(),
        )
        if row and row[0] is not None
    ]
    return min(keys) if keys else None


def dirty_cutoffs(
    connection: Any,
    cutoffs: Sequence[datetime],
    issuers: Sequence[UniverseIssuer],
    *,
    standard: str,
    universe: str,
    months: int,
    full: bool,
) -> tuple[list[datetime], str]:
    """The cutoffs a run has to visit, and why."""
    mark = None if full else read_watermark(connection, standard, universe)
    if full:
        return list(cutoffs), "full: requested"
    if mark is None:
        return list(cutoffs), "full: no watermark"
    if mark.months != months:
        return list(cutoffs), "full: months changed"
    if mark.issuers_sha != issuers_digest(issuers):
        return list(cutoffs), "full: universe changed"
    earliest = earliest_new_input(connection, issuers, since=mark.recorded_through)
    dirty = [
        cutoff
        for cutoff in cutoffs
        if (earliest is not None and cutoff >= earliest) or cutoff > mark.last_cutoff or cutoff in mark.retry_cutoffs
    ]
    since = earliest.isoformat() if earliest is not None else "no new input"
    return dirty, f"incremental: {len(dirty)} of {len(cutoffs)} cutoffs ({since})"


@dataclass(frozen=True)
class CutoffResult:
    cutoff: datetime
    report: BackfillReport


@dataclass
class HistoryReport:
    universe: str
    standard: str
    tick: datetime
    cutoffs: list[CutoffResult] = field(default_factory=list)
    cutoffs_total: int = 0
    scope: str = ""

    def _cells(self) -> Iterator[dict[str, Any]]:
        for result in self.cutoffs:
            yield from result.report.cells

    def counts(self) -> dict[str, int]:
        cells = list(self._cells())
        return {
            "cutoffs_visited": len(self.cutoffs),
            "cutoffs_skipped": max(self.cutoffs_total - len(self.cutoffs), 0),
            "cells_attempted": sum(1 for cell in cells if cell["status"] not in UNASKED_STATUSES),
            "cells_failed": sum(1 for cell in cells if cell["status"] in FAILED_STATUSES),
            "extractions_asked": sum(1 for cell in cells if cell["model_replayed"] is False),
            "replays": sum(1 for cell in cells if cell["model_replayed"] is True),
            "declines": sum(1 for cell in cells if cell["status"] == "model_declined"),
            "rows_written": sum(1 for cell in cells if cell["status"] == "resolved" and cell["fact_id"] is not None),
        }


def raise_if_every_attempt_failed(report: HistoryReport) -> None:
    counts = report.counts()
    attempted, failed = counts["cells_attempted"], counts["cells_failed"]
    if attempted and failed == attempted:
        raise HistoryFailure(
            f"every attempt failed: {failed} of {attempted} open cells over "
            f"{counts['cutoffs_visited']} cutoffs ended in an error or a capacity refusal"
        )


def run_standard_history(
    connection: Any,
    *,
    universe: str,
    standard_name: str,
    tick: datetime,
    months: int,
    http: Any = None,
    gateway: SourceGateway | None = None,
    store: RawObjectStore | None = None,
    log: Callable[[str], None] = print,
    full: bool = False,
) -> HistoryReport:
    cutoffs = month_end_cutoffs(tick, months)
    gateway = gateway or SourceGateway(connection, caller=f"{HEALTH_LOG_SOURCE}:{universe}:{standard_name}:history")
    issuers = resolve_issuers(connection, universe, gateway=gateway, http=http)
    dirty, scope = dirty_cutoffs(
        connection, cutoffs, issuers, standard=standard_name, universe=universe, months=months, full=full
    )
    report = HistoryReport(
        universe=universe, standard=standard_name, tick=tick, cutoffs_total=len(cutoffs), scope=scope
    )
    log(f"standard history {standard_name} over {universe}: {scope}")
    for cutoff in dirty:
        backfill = run_standard_backfill(
            connection,
            universe=universe,
            standard_name=standard_name,
            cutoff=cutoff,
            mode="backfill",
            http=http,
            gateway=gateway,
            store=store,
            log=log,
            issuers=issuers,
            record_summary=False,
        )
        report.cutoffs.append(CutoffResult(cutoff=cutoff, report=backfill))
    retry = frozenset(
        result.cutoff
        for result in report.cutoffs
        if any(cell["status"] in TRANSIENT_STATUSES for cell in result.report.cells)
    )
    # The end of the run, not its start: the filings that this run fetched were read by it, and a run of the
    # same lane cannot overlap it (the run queue holds the standards runs to one at a time).
    recorded_through = connection.execute("select clock_timestamp()").fetchone()[0]
    write_watermark(
        connection,
        standard_name,
        universe,
        Watermark(recorded_through, months, cutoffs[-1], issuers_digest(issuers), retry),
        scanned=len(report.cutoffs),
    )
    connection.commit()
    log(f"standard history done: {report.counts()}")
    return report
