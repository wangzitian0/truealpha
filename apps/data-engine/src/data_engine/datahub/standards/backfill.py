"""Generic standard backfill and probe loop over open universe cells (#733, #800)."""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from importlib import import_module
from typing import Any, Literal

from truealpha_contracts.ports import RawObjectStore

from data_engine.contracts.standards import STANDARDS, EvidenceRequirement, MetricStandard
from data_engine.datahub._helpers import has_table, safe_fetchall
from data_engine.datahub.standards.filing_extraction import ExtractionOutcome
from data_engine.datahub.standards.planner import (
    OpenCell,
    UniverseIssuer,
    open_cells,
    resolve_missing_ciks,
    universe_issuers,
)
from data_engine.sources import sec
from data_engine.sources.gateway import SourceGateway

Mode = Literal["backfill", "probe"]
HEALTH_LOG_SOURCE = "standard-backfill"
#: The cells this run asked about and got no answer for. A cell without a CIK is a standing
#: identity gap (`no_identifier`): the coverage report counts it, and it does not fail the run.
FAILED_STATUSES = ("error", "deferred_capacity")
#: The cells no source was asked about, for want of an identifier.
UNASKED_STATUSES = ("no_identifier",)


@dataclass
class BackfillReport:
    universe: str
    standard: str
    mode: Mode
    cutoff: datetime
    issuers: int = 0
    open: int = 0
    open_by_reason: Counter[str] = field(default_factory=Counter)
    outcomes: Counter[str] = field(default_factory=Counter)
    cells: list[dict[str, Any]] = field(default_factory=list)

    @property
    def failed(self) -> int:
        """Count the cells that got no answer: an error or a refused capacity."""
        return sum(self.outcomes.get(status, 0) for status in FAILED_STATUSES)

    def summary(self) -> dict[str, Any]:
        refused_ciks = sorted(
            {
                int(cell["cik"])
                for cell in self.cells
                if cell.get("cik") is not None and cell.get("status") in ("no_candidate", "no_annual_filing")
            }
        )
        return {
            "universe": self.universe,
            "standard": self.standard,
            "mode": self.mode,
            "cutoff": self.cutoff.isoformat(),
            "issuers": self.issuers,
            "open_cells": self.open,
            "open_by_reason": dict(self.open_by_reason),
            "outcomes": dict(self.outcomes),
            "refused_ciks": refused_ciks,
        }


def resolve_issuers(
    connection: Any,
    universe: str,
    *,
    gateway: SourceGateway,
    http: Any = None,
    cutoff: datetime | None = None,
) -> list[UniverseIssuer]:
    issuers = (
        universe_issuers(connection, universe, cutoff=cutoff)
        if cutoff is not None
        else universe_issuers(connection, universe)
    )
    if any(issuer.cik is None for issuer in issuers):
        issuers = resolve_missing_ciks(issuers, sec.ticker_cik_index(http, via=gateway))
    return issuers


def run_standard_backfill(
    connection: Any,
    *,
    universe: str,
    standard_name: str,
    cutoff: datetime,
    mode: Mode,
    max_issuers: int = 0,
    http: Any = None,
    gateway: SourceGateway | None = None,
    store: RawObjectStore | None = None,
    log: Callable[[str], None] = print,
    issuers: list[UniverseIssuer] | None = None,
    record_summary: bool = True,
) -> BackfillReport:
    standard = STANDARDS[standard_name]
    report = BackfillReport(universe=universe, standard=standard_name, mode=mode, cutoff=cutoff)
    gateway = gateway or SourceGateway(connection, caller=f"{HEALTH_LOG_SOURCE}:{universe}:{standard_name}")
    if issuers is None:
        issuers = resolve_issuers(connection, universe, gateway=gateway, http=http, cutoff=cutoff)
    report.issuers = len(issuers)
    cells = open_cells(connection, issuers, standard=standard, cutoff=cutoff)
    report.open = len(cells)
    report.open_by_reason.update(cell.reason for cell in cells)
    log(
        f"standard backfill {standard_name} over {universe} at {cutoff.isoformat()} [{mode}]: "
        f"{report.open}/{report.issuers} cells open ({dict(report.open_by_reason)})"
    )
    if max_issuers > 0:
        cells = cells[:max_issuers]

    own_http = http is None and cells and standard.evidence is EvidenceRequirement.FILING_SPAN
    client = sec.client() if own_http else http
    try:
        for cell in cells:
            outcome = _resolve(cell, standard, connection, client, gateway, cutoff, mode, store)
            report.outcomes[outcome.status] += 1
            report.cells.append(_cell_record(cell, outcome))
            log(_cell_line(cell, outcome))
            connection.commit()
    finally:
        if own_http and client is not None:
            client.close()

    if record_summary:
        _persist_summary(connection, report)
    connection.commit()
    log(f"standard backfill done: {json.dumps(report.summary(), sort_keys=True)}")
    return report


def _resolve(
    cell: OpenCell,
    standard: MetricStandard,
    connection: Any,
    http: Any,
    gateway: SourceGateway,
    cutoff: datetime,
    mode: Mode,
    store: RawObjectStore | None,
) -> ExtractionOutcome:
    if cell.issuer.cik is None:
        return ExtractionOutcome(
            0, "no_identifier", detail="issuer has no CIK in the universe plane or the SEC crosswalk"
        )
    if standard.evidence is not EvidenceRequirement.FILING_SPAN:
        return ExtractionOutcome(
            cell.issuer.cik,
            "error",
            detail=f"standard backfill drives {EvidenceRequirement.FILING_SPAN.value} adapters only, "
            f"not {standard.evidence.value}",
        )
    call_extract = partial(
        _adapter(standard),
        connection=connection,
        http=http,
        gateway=gateway,
        standard=standard,
        cutoff=cutoff,
        write=mode == "backfill",
        store=store,
        issuer_label=f"{cell.issuer.ticker} ({cell.issuer.issuer_id})",
    )
    outcome = call_extract(cell.issuer.cik)
    if outcome.status == "no_annual_filing" and cell.issuer.predecessor_cik is not None:
        outcome = call_extract(cell.issuer.predecessor_cik, record_cik=cell.issuer.cik)
    return outcome


def _adapter(standard: MetricStandard) -> Callable[..., ExtractionOutcome]:
    module_name, _, attribute = standard.adapter.partition(":")
    try:
        resolved = getattr(import_module(module_name), attribute)
    except (ImportError, AttributeError) as error:
        raise LookupError(
            f"standard {standard.metric!r} declares adapter {standard.adapter!r}, which does not resolve"
        ) from error
    if not callable(resolved):
        raise LookupError(
            f"standard {standard.metric!r} declares adapter {standard.adapter!r}, "
            f"which resolves to {type(resolved).__name__}, not a callable"
        )
    return resolved


def _cell_record(cell: OpenCell, outcome: ExtractionOutcome) -> dict[str, Any]:
    return {
        "issuer_id": cell.issuer.issuer_id,
        "ticker": cell.issuer.ticker,
        "cik": cell.issuer.cik,
        "open_reason": cell.reason,
        "status": outcome.status,
        "value": outcome.value,
        "as_of": outcome.as_of.isoformat() if outcome.as_of else None,
        "accession": outcome.accession,
        "filing_date": outcome.filing_date.isoformat() if outcome.filing_date else None,
        "candidates": [c.value for c in outcome.candidates],
        "extractor": outcome.extractor,
        "fact_id": outcome.fact_id,
        "detail": outcome.detail,
        "model_replayed": outcome.model_replayed,
    }


def _cell_line(cell: OpenCell, outcome: ExtractionOutcome) -> str:
    head = f"  {cell.issuer.ticker:<6} cik={cell.issuer.cik} open={cell.reason:<9} -> {outcome.status}"
    if outcome.status in ("resolved", "already_recorded"):
        return (
            f"{head} value={outcome.value} accession={outcome.accession} filed={outcome.filing_date} "
            f"fact_id={outcome.fact_id} extractor={outcome.extractor}"
        )
    if outcome.status == "model_declined":
        return f"{head} candidates={[c.value for c in outcome.candidates]} {outcome.detail}"
    if outcome.status == "needs_model_selection":
        return f"{head} candidates={[c.value for c in outcome.candidates]} accession={outcome.accession}"
    return f"{head} {outcome.detail}"


def summary_metric(standard: str, universe: str, mode: Mode, status: str) -> str:
    return f"{standard}:{universe}:{mode}:{status}"


def completed_metric(standard: str, universe: str) -> str:
    return summary_metric(standard, universe, "backfill", "open_cells")


def _persist_summary(connection: Any, report: BackfillReport) -> None:
    note = json.dumps(report.summary(), sort_keys=True)
    rows = [*sorted(report.outcomes.items()), ("open_cells", report.open)]
    for status, count in rows:
        connection.execute(
            "insert into staging.ingestion_health_log (source, metric, value, note) values (%s, %s, %s, %s)",
            (HEALTH_LOG_SOURCE, summary_metric(report.standard, report.universe, report.mode, status), count, note),
        )


def _recent_refused_ciks(
    connection: Any,
    *,
    metric: str,
    standard: str,
    cutoff: datetime,
) -> set[int]:
    refused: set[int] = set()
    note_row = connection.execute(
        "select note from staging.ingestion_health_log "
        "where source = %s and metric = %s and note is not null "
        "order by logged_at desc, id desc limit 1",
        (HEALTH_LOG_SOURCE, metric),
    ).fetchone()
    if note_row and note_row[0]:
        try:
            payload = json.loads(str(note_row[0]))
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            for raw_cik in payload.get("refused_ciks") or ():
                if isinstance(raw_cik, int):
                    refused.add(raw_cik)
                elif isinstance(raw_cik, str) and raw_cik.isdigit():
                    refused.add(int(raw_cik))
    if standard == "segment_revenue" and has_table(connection, "staging.model_invocations"):
        inv_rows = safe_fetchall(
            connection,
            "select distinct subject_cik from staging.model_invocations "
            "where standard = 'segment_revenue' and started_at >= %s and started_at <= %s",
            (cutoff - timedelta(days=30), cutoff),
        )
        for row in inv_rows:
            if row and row[0] is not None:
                refused.add(int(row[0]))
    return refused


def never_backfilled(
    connection: Any,
    *,
    universes: Sequence[str],
    standards: Sequence[str],
    cutoff: datetime | None = None,
    cooldown: timedelta = timedelta(hours=24),
    deadline: float | None = None,
) -> list[tuple[str, str]]:
    """Return `(universe, standard)` pairs that have never backfilled or retain unvisited open cells past cooldown."""
    now = cutoff.astimezone(UTC) if cutoff is not None else datetime.now(UTC)
    expected = {
        completed_metric(standard, universe): (universe, standard) for universe in universes for standard in standards
    }
    if not expected:
        return []
    rows = connection.execute(
        "select metric, max(logged_at) from staging.ingestion_health_log "
        "where source = %s and metric = any(%s) group by metric",
        (HEALTH_LOG_SOURCE, sorted(expected)),
    ).fetchall()
    last_logged: dict[str, datetime | None] = {}
    for row in rows:
        if not row:
            continue
        metric_name = str(row[0])
        logged_at = row[1] if len(row) > 1 and isinstance(row[1], datetime) else None
        if logged_at is not None and logged_at.tzinfo is None:
            logged_at = logged_at.replace(tzinfo=UTC)
        last_logged[metric_name] = logged_at

    pending: list[tuple[str, str]] = []
    resolvable_by_universe: dict[str, list[UniverseIssuer]] = {}
    for metric, pair in expected.items():
        if metric not in last_logged:
            pending.append(pair)
            continue
        logged_at = last_logged[metric]
        if logged_at is not None and (now - logged_at) < cooldown:
            continue
        if deadline is not None and time.monotonic() >= deadline:
            break
        universe, standard = pair
        try:
            if universe not in resolvable_by_universe:
                resolvable_by_universe[universe] = [
                    issuer for issuer in universe_issuers(connection, universe, cutoff=now) if issuer.cik is not None
                ]
            resolvable = resolvable_by_universe[universe]
            if not resolvable:
                continue
            cells = open_cells(connection, resolvable, standard=STANDARDS[standard], cutoff=now)
        except Exception:  # noqa: BLE001
            if not getattr(connection, "autocommit", False) and callable(getattr(connection, "rollback", None)):
                connection.rollback()
            resolvable_by_universe.setdefault(universe, [])
            continue
        if not cells:
            continue
        refused_ciks = _recent_refused_ciks(connection, metric=metric, standard=standard, cutoff=now)
        if any(cell.issuer.cik not in refused_ciks for cell in cells):
            pending.append(pair)
    return pending
