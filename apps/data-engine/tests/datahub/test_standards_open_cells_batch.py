"""Tests for batched `open_cells()` SQL in `data_engine.datahub.standards.planner` (#2118)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
import pytest
from data_engine.contracts.standards import STANDARDS
from data_engine.datahub.standards.planner import OpenCell, UniverseIssuer, open_cells


class _FakeCursor:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


class _RecordingConn:
    def __init__(self, best_rows: list[tuple[Any, ...]], newer_rows: list[tuple[Any, ...]]) -> None:
        self.best_rows = best_rows
        self.newer_rows = newer_rows
        self.calls: list[tuple[str, Any]] = []

    def execute(self, sql: str, params: Any = None) -> _FakeCursor:
        self.calls.append((" ".join(sql.split()), params))
        if "with candidates as" in sql.lower():
            return _FakeCursor(self.newer_rows)
        return _FakeCursor(self.best_rows)


def _issuer(cik: int | None, idx: int) -> UniverseIssuer:
    return UniverseIssuer(
        issuer_id=f"issuer:cik:{cik:010d}" if cik is not None else f"issuer:none:{idx}",
        ticker=f"T{idx}",
        listing_id=f"listing:xnas:t{idx}",
        cik=cik,
    )


@pytest.mark.contract
def test_open_cells_batches_headcount_and_covers_all_reasons_over_500_issuers() -> None:
    cutoff = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    fresh_at = datetime(2026, 3, 1, 15, 0, tzinfo=UTC)
    stale_at = cutoff - timedelta(days=401)
    period_end = date(2025, 12, 31)

    issuers = [_issuer(None, 0)] + [_issuer(1000 + i, i) for i in range(1, 500)]
    best_rows: list[tuple[Any, ...]] = [
        # CIK 1001: ineligible first row (missing filed=), falls back to eligible 10k-extraction (fresh -> not open)
        (1001, "10k-extraction", fresh_at, "accession=0000001001-26-000001", period_end),
        (1001, "10k-extraction", fresh_at, "accession=0000001001-26-000002 filed=2026-03-01", period_end),
        # CIK 1002: all rows ineligible -> no_fact
        (1002, "10k-extraction", fresh_at, "missing-citation", period_end),
        # CIK 1003: seed_only (manual-review is not in evidence_bearing_sources)
        (1003, "manual-review", fresh_at, "accession=0000001003-26-000001 filed=2026-03-01", period_end),
        # CIK 1004: stale by age
        (1004, "10k-extraction", stale_at, "accession=0000001004-26-000001 filed=2025-04-26", date(2024, 12, 31)),
        # CIK 1005: fresh fact, but newer annual filing exists -> stale
        (1005, "10k-extraction", fresh_at, "accession=0000001005-26-000001 filed=2026-03-01", period_end),
    ]
    # Remaining CIKs 1006..1499: fresh and no newer filing (not open), except 1499 omitted -> no_fact
    for cik in range(1006, 1499):
        best_rows.append(
            (cik, "10k-extraction", fresh_at, f"accession={cik:010d}-26-000001 filed=2026-03-01", period_end)
        )

    conn = _RecordingConn(best_rows=best_rows, newer_rows=[(1005,)])
    cells = open_cells(conn, issuers, standard=STANDARDS["employees_total"], cutoff=cutoff)

    assert len(conn.calls) <= 2
    assert len(conn.calls) == 2

    best_sql, best_params = conn.calls[0]
    assert "source <> 'curated-10k-2025'" in best_sql
    assert "extractor <>" not in best_sql
    assert len(best_params[0]) == 499  # all non-None CIKs

    newer_sql, newer_params = conn.calls[1]
    assert "unnest(" in newer_sql.lower()
    assert "substring(f.source_record_id from '^filing-document:cik[^:]+:') = c.filing_prefix" in newer_sql.lower()
    # Only fresh evidence-bearing candidates (not None, not no_fact, not seed_only, not age-stale) are checked:
    # 1001, 1005, 1006..1498 => 1 + 1 + 493 = 495 candidates
    assert len(newer_params[0]) == 495
    assert 1004 not in newer_params[0]
    assert 1003 not in newer_params[0]

    assert cells == [
        OpenCell(issuers[0], "no_fact", None, None),
        OpenCell(issuers[2], "no_fact", None, None),
        OpenCell(issuers[3], "seed_only", "manual-review", fresh_at),
        OpenCell(issuers[4], "stale", "10k-extraction", stale_at),
        OpenCell(issuers[5], "stale", "10k-extraction", fresh_at),
        OpenCell(issuers[499], "no_fact", None, None),
    ]


@pytest.mark.contract
def test_open_cells_non_headcount_uses_distinct_on_and_withdrawn_extractors() -> None:
    cutoff = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    fresh_at = datetime(2026, 3, 1, 15, 0, tzinfo=UTC)
    issuers = [_issuer(2001, 1), _issuer(2002, 2)]
    conn = _RecordingConn(best_rows=[(2001, "10k-segment-extraction", fresh_at)], newer_rows=[])

    cells = open_cells(conn, issuers, standard=STANDARDS["segment_revenue"], cutoff=cutoff)

    assert len(conn.calls) == 2
    best_sql, best_params = conn.calls[0]
    assert "select distinct on (cik) cik, source, knowable_at" in best_sql.lower()
    assert "extractor <> all(%s::text[])" in best_sql.lower()
    assert list(STANDARDS["segment_revenue"].plane.withdrawn_extractors) in best_params
    assert cells == [OpenCell(issuers[1], "no_fact", None, None)]


@pytest.mark.contract
def test_open_cells_skips_queries_when_no_ciks_or_no_fresh_candidates() -> None:
    cutoff = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    assert open_cells(_RecordingConn([], []), [], standard=STANDARDS["employees_total"], cutoff=cutoff) == []

    no_cik_conn = _RecordingConn([], [])
    assert open_cells(no_cik_conn, [_issuer(None, 0)], standard=STANDARDS["employees_total"], cutoff=cutoff) == [
        OpenCell(_issuer(None, 0), "no_fact", None, None)
    ]
    assert len(no_cik_conn.calls) == 0

    no_fresh_conn = _RecordingConn(best_rows=[], newer_rows=[])
    assert open_cells(no_fresh_conn, [_issuer(3001, 1)], standard=STANDARDS["employees_total"], cutoff=cutoff) == [
        OpenCell(_issuer(3001, 1), "no_fact", None, None)
    ]
    assert len(no_fresh_conn.calls) == 1


@pytest.mark.deps
def test_open_cells_batched_sql_executes_against_postgres(connection: psycopg.Connection[Any]) -> None:
    cutoff = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    fresh_at = datetime(2026, 3, 1, 15, 0, tzinfo=UTC)
    stale_at = cutoff - timedelta(days=401)
    period_end = date(2025, 12, 31)

    issuers = [
        _issuer(9900001, 1),  # curated-10k-2025 ignored + ineligible first row falls back to eligible fresh -> closed
        _issuer(9900002, 2),  # manual-review -> seed_only
        _issuer(9900003, 3),  # fresh fact with newer 10-K in raw.fetches -> stale
        _issuer(9900004, 4),  # no rows -> no_fact
        _issuer(9900005, 5),  # age-stale -> stale
    ]

    # 9900001: curated-10k-2025, ineligible 10k-extraction, and older eligible 10k-extraction
    connection.execute(
        """
        insert into staging.issuer_headcount_facts
            (cik, headcount, knowable_at, period_end, source, evidence_ref, confidence)
        values
            (%s, 100, %s, %s, 'curated-10k-2025', 'curated', 0.90),
            (%s, 101, %s, %s, '10k-extraction', 'bad-ref', 0.85),
            (%s, 102, %s, %s, '10k-extraction', 'accession=0009900001-26-000001 filed=2026-03-01', 0.85),
            (%s, 200, %s, %s, 'manual-review', 'accession=0009900002-26-000001 filed=2026-03-01', 0.70),
            (%s, 300, %s, %s, '10k-extraction', 'accession=0009900003-26-000001 filed=2026-03-01', 0.85),
            (%s, 500, %s, %s, '10k-extraction', 'accession=0009900005-25-000001 filed=2025-04-26', 0.85)
        """,
        (
            9900001,
            fresh_at + timedelta(days=1),
            period_end,
            9900001,
            fresh_at + timedelta(hours=1),
            period_end,
            9900001,
            fresh_at,
            period_end,
            9900002,
            fresh_at,
            period_end,
            9900003,
            fresh_at,
            period_end,
            9900005,
            stale_at,
            date(2024, 12, 31),
        ),
    )
    connection.execute(
        """
        insert into raw.fetches
            (source, source_record_id, payload_sha256, object_uri, content_type, byte_length,
             source_published_at, fetched_at, recorded_at, metadata)
        values
            ('sec', 'filing-document:CIK0009900003:0009900003-26-000002:doc.htm', %s,
             's3://truealpha-raw/test/9900003.htm', 'text/html', 10, %s, %s, %s, '{"form":"10-K"}'::jsonb)
        """,
        ("a" * 64, fresh_at + timedelta(days=10), fresh_at + timedelta(days=10), fresh_at + timedelta(days=10)),
    )

    headcount_cells = open_cells(connection, issuers, standard=STANDARDS["employees_total"], cutoff=cutoff)
    assert headcount_cells == [
        OpenCell(issuers[1], "seed_only", "manual-review", fresh_at),
        OpenCell(issuers[2], "stale", "10k-extraction", fresh_at),
        OpenCell(issuers[3], "no_fact", None, None),
        OpenCell(issuers[4], "stale", "10k-extraction", stale_at),
    ]

    # Segment revenue plane: withdrawn extractor row is filtered out, leaving no_fact for 9900004
    connection.execute(
        """
        insert into staging.issuer_segment_revenue_facts
            (cik, segment_name, segment_revenue, partition_id, partition_total, partition_residual,
             knowable_at, period_end, source, evidence_ref, extractor, confidence)
        values
            (%s, 'All', 1000, %s, 1000, 0, %s, %s, '10k-segment-extraction',
             'accession=0009900004-26-000001 filed=2026-03-01', 'rule:single-segment:v1', 0.85),
            (%s, 'Core', 1000, %s, 1000, 0, %s, %s, '10k-segment-extraction',
             'accession=0009900001-26-000001 filed=2026-03-01', 'rule:xbrl-tag:v1', 0.90)
        """,
        (
            9900004,
            "segment-partition:" + "b" * 64,
            fresh_at,
            period_end,
            9900001,
            "segment-partition:" + "c" * 64,
            fresh_at,
            period_end,
        ),
    )
    segment_cells = open_cells(
        connection, [issuers[0], issuers[3]], standard=STANDARDS["segment_revenue"], cutoff=cutoff
    )
    assert segment_cells == [OpenCell(issuers[3], "no_fact", None, None)]
