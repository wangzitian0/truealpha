"""Focused tests for #2071: standard backfill catch-up cooldown, visited-refused theme purity, and #822 guard."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import dagster as dg
import pytest
from data_engine.contracts.standards import STANDARDS
from data_engine.contracts.theme_purity import THEMES
from data_engine.datahub.capture_core import theme_purity
from data_engine.datahub.standards import backfill, filing_extraction, segment_extraction
from data_engine.datahub.standards.planner import OpenCell, UniverseIssuer
from data_engine.lanes import standards as standards_lane
from data_engine.sources import gateway, llm
from factors.base.theme_purity import ThemePurity
from factors.types import FactorResult, UnitFamily
from truealpha_contracts.reasons import ReasonClass, registration

pytestmark = pytest.mark.contract


def test_never_backfilled_respects_cooldown_and_skips_refused_ciks(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    issuer_open = UniverseIssuer(
        issuer_id="issuer:cik:0000320193", ticker="AAPL", listing_id="listing:xnas:aapl", cik=320193
    )
    issuer_refused = UniverseIssuer(
        issuer_id="issuer:cik:0000789019", ticker="MSFT", listing_id="listing:xnas:msft", cik=789019
    )

    monkeypatch.setattr(backfill, "universe_issuers", lambda *_a, **_k: [issuer_open, issuer_refused])
    monkeypatch.setattr(backfill, "has_table", lambda *_a, **_k: False)

    open_list = [OpenCell(issuer_open, "no_fact", None, None), OpenCell(issuer_refused, "no_fact", None, None)]
    monkeypatch.setattr(backfill, "open_cells", lambda *_a, **_k: open_list)

    class _FakeCursor:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self._rows = rows

        def fetchall(self) -> list[tuple[Any, ...]]:
            return self._rows

        def fetchone(self) -> tuple[Any, ...] | None:
            return self._rows[0] if self._rows else None

    class _Conn:
        def __init__(self, logged: list[tuple[Any, ...]], note: str | None = None) -> None:
            self._logged = logged
            self._note = note

        def execute(self, sql: str, _params: Any = None) -> _FakeCursor:
            if "max(logged_at)" in sql:
                return _FakeCursor(self._logged)
            if "select note from staging.ingestion_health_log" in sql:
                return _FakeCursor([(self._note,)] if self._note is not None else [])
            return _FakeCursor([])

    metric = backfill.completed_metric("segment_revenue", "sp500")

    # 1. Never logged -> returned
    assert backfill.never_backfilled(_Conn([]), universes=["sp500"], standards=["segment_revenue"], cutoff=now) == [
        ("sp500", "segment_revenue")
    ]

    # 2. Within cooldown (<24h) -> skipped
    recent = [(metric, now - timedelta(hours=2))]
    assert (
        backfill.never_backfilled(_Conn(recent), universes=["sp500"], standards=["segment_revenue"], cutoff=now) == []
    )

    # 3. Past cooldown with an unvisited open cell -> returned
    stale_log = [(metric, now - timedelta(hours=30))]
    note_one_refused = json.dumps({"refused_ciks": [789019]})
    assert backfill.never_backfilled(
        _Conn(stale_log, note=note_one_refused), universes=["sp500"], standards=["segment_revenue"], cutoff=now
    ) == [("sp500", "segment_revenue")]

    # 4. Past cooldown and ALL open cells were already refused -> skipped
    note_all_refused = json.dumps({"refused_ciks": [320193, 789019]})
    assert (
        backfill.never_backfilled(
            _Conn(stale_log, note=note_all_refused), universes=["sp500"], standards=["segment_revenue"], cutoff=now
        )
        == []
    )


def test_standard_backfill_catchup_sensor_emits_date_bucketed_run_key(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed_now = datetime(2026, 12, 11, 15, 30, 0, tzinfo=UTC)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    class _Conn:
        def __enter__(self) -> _Conn:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    monkeypatch.setattr(standards_lane, "datetime", _FixedDatetime)
    monkeypatch.setattr(standards_lane.settings, "image_digest", "sha256:testdigest")
    monkeypatch.setattr(standards_lane, "scheduled_universe_names", lambda: ("sp500",))
    monkeypatch.setattr(standards_lane, "standards_to_run", lambda _s: ("segment_revenue",))
    monkeypatch.setattr(standards_lane, "never_backfilled", lambda *_a, **_k: [("sp500", "segment_revenue")])
    monkeypatch.setattr(standards_lane.db, "connect", lambda: _Conn())

    ctx = dg.build_sensor_context(cursor="sha256:testdigest")
    requests = list(standards_lane.standard_backfill_catchup_sensor(ctx))
    assert len(requests) == 1
    assert isinstance(requests[0], dg.RunRequest)
    assert requests[0].run_key == "catchup:2026-12-11:sp500:segment_revenue"


def test_theme_purity_distinguishes_visited_refused_from_unvisited(monkeypatch: pytest.MonkeyPatch) -> None:
    cutoff = datetime(2026, 4, 1, tzinfo=UTC)
    run_id = "capture-run:" + "b" * 64
    partitioned = theme_purity.IssuerPartition(
        cik=320193,
        partition_id="part-1",
        period_end=date(2025, 12, 31),
        consolidated_revenue=Decimal("100"),
        partition_residual=Decimal("0"),
        parts=(("Hardware", Decimal("100")),),
        descriptions=("Hardware",),
        accession="0000320193-26-000001",
        extraction_confidence=Decimal("0.9"),
        extractor="rule:xbrl-tag:v1",
    )
    monkeypatch.setattr(theme_purity, "load_partitions", lambda *_a, **_k: (partitioned,))
    monkeypatch.setattr(theme_purity, "_resolve_member_tickers", lambda *_a, **_k: {})
    monkeypatch.setattr(theme_purity, "has_table", lambda *_a, **_k: True)
    monkeypatch.setattr(
        theme_purity,
        "safe_fetchall",
        lambda _conn, sql, _params=(): [(947484,)] if "from staging.model_invocations" in sql else [],
    )

    def _fake_compute(_conn: Any, partition: theme_purity.IssuerPartition, definition: Any, **_k: Any):
        result = FactorResult(
            factor="theme_purity",
            entity_id="issuer:aapl",
            value=Decimal("0.75"),
            unit_family=UnitFamily.RATIO,
            confidence=Decimal("0.9"),
            as_of=cutoff,
            flags=[],
        )
        return (
            ThemePurity(
                entity_id="issuer:aapl",
                theme=definition.theme,
                result=result,
                consolidated_revenue=partition.consolidated_revenue,
                in_theme_revenue=Decimal("75"),
                out_of_theme_revenue=Decimal("25"),
                unclassified_revenue=Decimal("0"),
                partition_residual=Decimal("0"),
                segments=1,
            ),
            "llm:classifier:v1",
        )

    monkeypatch.setattr(theme_purity, "compute_for_theme", _fake_compute)

    class _Res:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self._rows = rows

        def fetchall(self) -> list[tuple[Any, ...]]:
            return self._rows

    class _Conn:
        def __init__(self) -> None:
            self.inserted: list[tuple[Any, ...]] = []

        def execute(self, sql: str, params: Any = None) -> _Res:
            low = " ".join(sql.lower().split())
            if "join staging.core_snapshot_members" in low and "raw.capture_source_vintages" in low:
                return _Res(
                    [
                        ("issuer:aapl", "companyfacts:CIK0000320193"),
                        ("issuer:visited_refused", "companyfacts:CIK0000947484"),
                        ("issuer:unvisited", "companyfacts:CIK0000123456"),
                    ]
                )
            if "join staging.core_snapshot_members" in low:
                return _Res([("issuer:aapl",), ("issuer:visited_refused",), ("issuer:unvisited",)])
            if low.startswith("insert into mart.issuer_theme_purity"):
                assert isinstance(params, tuple)
                self.inserted.append(params)
            return _Res([])

    conn = _Conn()
    theme_purity.materialize_theme_purity(conn, run_id=run_id, cutoff=cutoff, persist_invocations=False)  # type: ignore[arg-type]

    visited_rows = [r for r in conn.inserted if r[1] == "issuer:visited_refused"]
    unvisited_rows = [r for r in conn.inserted if r[1] == "issuer:unvisited"]
    assert len(visited_rows) == len(THEMES)
    assert len(unvisited_rows) == len(THEMES)
    assert all(r[18] == ["no_ixbrl_segment_tags"] and r[19] == "lane:unvisited:v1" for r in visited_rows)
    assert all(r[18] == ["no_segment_partition"] and r[19] == "lane:unvisited:v1" for r in unvisited_rows)
    assert registration("no_ixbrl_segment_tags").reason_class is ReasonClass.WORLD_ABSENCE  # type: ignore[union-attr]
    assert registration("no_segment_partition").reason_class is ReasonClass.PIPELINE_GAP  # type: ignore[union-attr]


def test_segment_extraction_still_refuses_single_segment_llm_prose(monkeypatch: pytest.MonkeyPatch) -> None:
    """#822 guard: single-part LLM fallback must never declare a single-segment issuer."""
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
        accession="0000320193-26-000002",
        form="10-K",
        filing_date=date(2026, 2, 1),
        primary_document="doc.htm",
        url="https://example.invalid/doc.htm",
        body=b"<html><body>We operate in a single reportable segment across all products.</body></html>",
    )
    oracle = segment_extraction.ConsolidatedRevenue(value=Decimal("1000000000"), period_end=date(2025, 12, 31))
    monkeypatch.setattr(segment_extraction, "fetch_annual_filing", lambda *_a, **_k: doc)
    monkeypatch.setattr(segment_extraction, "consolidated_revenue", lambda *_a, **_k: oracle)

    single_part_payload = json.dumps(
        {
            "segments": [{"name": "Single reportable segment", "revenue_usd": "1000000000"}],
            "reason": "prose says one segment",
        }
    )

    def _transport(_u: str, _h: dict[str, str], _b: bytes) -> tuple[int, bytes]:
        body = {
            "model": "glm-5.3-flash",
            "choices": [{"finish_reason": "stop", "message": {"content": single_part_payload}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10},
        }
        return 200, json.dumps(body).encode()

    outcome = segment_extraction.extract_segment_revenue(
        320193,
        connection=_NoWriteConn(),
        http=None,
        gateway=None,
        standard=STANDARDS["segment_revenue"],
        cutoff=datetime(2026, 3, 1, tzinfo=UTC),
        write=False,
        model_transport=_transport,
    )
    assert outcome.status == "no_candidate"


def test_never_backfilled_caches_universe_issuers_and_respects_deadline_and_sensor_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import psycopg

    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    issuer_open = UniverseIssuer(
        issuer_id="issuer:cik:0000320193", ticker="AAPL", listing_id="listing:xnas:aapl", cik=320193
    )
    universe_calls: list[str] = []

    def _counting_issuers(_conn: Any, universe: str, **_kw: Any) -> list[UniverseIssuer]:
        universe_calls.append(universe)
        return [issuer_open]

    monkeypatch.setattr(backfill, "universe_issuers", _counting_issuers)
    monkeypatch.setattr(backfill, "open_cells", lambda *_a, **_k: [])
    monkeypatch.setattr(backfill, "has_table", lambda *_a, **_k: False)

    class _Cur:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self._rows = rows

        def fetchall(self) -> list[tuple[Any, ...]]:
            return self._rows

    class _Conn:
        autocommit = False

        def execute(self, sql: str, _params: Any = None) -> _Cur:
            if "max(logged_at)" in sql:
                return _Cur(
                    [
                        (backfill.completed_metric("employees_total", "sp500"), now - timedelta(hours=30)),
                        (backfill.completed_metric("segment_revenue", "sp500"), now - timedelta(hours=30)),
                    ]
                )
            return _Cur([])

        def rollback(self) -> None:
            return None

    # 1. universe_issuers called once for sp500 across two standards
    assert (
        backfill.never_backfilled(
            _Conn(),
            universes=["sp500"],
            standards=["employees_total", "segment_revenue"],
            cutoff=now,
        )
        == []
    )
    assert universe_calls == ["sp500"]

    # 2. Expired deadline stops before querying universe_issuers
    universe_calls.clear()
    assert (
        backfill.never_backfilled(
            _Conn(),
            universes=["sp500"],
            standards=["employees_total", "segment_revenue"],
            cutoff=now,
            deadline=0.0,
        )
        == []
    )
    assert universe_calls == []

    # 3. Sensor sets short statement_timeout, passes ~25s deadline, and skips cleanly on psycopg.Error
    seen_sql: list[tuple[str, Any]] = []
    seen_deadlines: list[float | None] = []

    class _SensorConn:
        def __enter__(self) -> _SensorConn:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def execute(self, sql: str, params: Any = None) -> None:
            seen_sql.append((sql, params))

    monkeypatch.setattr(standards_lane.settings, "image_digest", "sha256:testdigest")
    monkeypatch.setattr(standards_lane, "scheduled_universe_names", lambda: ("sp500",))
    monkeypatch.setattr(standards_lane, "standards_to_run", lambda _s: ("segment_revenue",))
    monkeypatch.setattr(standards_lane.db, "connect", lambda: _SensorConn())

    def _capture_never(_conn: Any, **kw: Any) -> list[tuple[str, str]]:
        seen_deadlines.append(kw.get("deadline"))
        return []

    monkeypatch.setattr(standards_lane, "never_backfilled", _capture_never)
    ctx = dg.build_sensor_context(cursor="sha256:testdigest")
    skips = list(standards_lane.standard_backfill_catchup_sensor(ctx))
    assert len(skips) == 1 and isinstance(skips[0], dg.SkipReason)
    assert any("statement_timeout" in sql and params == ("5000ms",) for sql, params in seen_sql)
    assert seen_deadlines and seen_deadlines[0] is not None

    monkeypatch.setattr(
        standards_lane,
        "never_backfilled",
        lambda *_a, **_k: (_ for _ in ()).throw(psycopg.errors.QueryCanceled("timeout")),
    )
    err_skips = list(standards_lane.standard_backfill_catchup_sensor(ctx))
    assert len(err_skips) == 1 and isinstance(err_skips[0], dg.SkipReason)
    assert "QueryCanceled" in str(err_skips[0].skip_message)


def test_stale_segment_partition_predating_newer_revenue_is_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Partitions predating newer annual consolidated_revenue carry `stale_period` and STALE/DEGRADED status (#2128)."""
    cutoff = datetime(2026, 6, 1, tzinfo=UTC)
    run_id = "capture-run:" + "b" * 64

    class _FakeCur:
        def __init__(self, conn: _FakeConn) -> None:
            self._conn = conn
            self._res: list[tuple[Any, ...]] = []

        def __enter__(self) -> _FakeCur:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def execute(self, sql: str, params: Any = None) -> _FakeCur:
            low = " ".join(sql.lower().split())
            if low.startswith("select to_regclass("):
                self._res = [(params[0],)]
            else:
                self._res = self._conn.execute(sql, params).fetchall()
            return self

        def fetchone(self) -> tuple[Any, ...] | None:
            return self._res[0] if self._res else None

        def fetchall(self) -> list[tuple[Any, ...]]:
            return self._res

    class _Res:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self._rows = rows

        def fetchall(self) -> list[tuple[Any, ...]]:
            return self._rows

    class _FakeConn:
        def __init__(self) -> None:
            self.inserted: list[tuple[Any, ...]] = []

        def cursor(self) -> _FakeCur:
            return _FakeCur(self)

        def execute(self, sql: str, params: Any = None) -> _Res:
            low = " ".join(sql.lower().split())
            if "join staging.core_snapshot_members" in low and "raw.capture_source_vintages" in low:
                return _Res([("issuer:aapl", "companyfacts:CIK0000320193")])
            if "join staging.core_snapshot_members" in low:
                return _Res([("issuer:aapl",)])
            if "from vintage v" in low:
                return _Res(
                    [
                        (
                            320193,
                            "part:aapl:2024",
                            date(2024, 9, 28),
                            Decimal("391000000000"),
                            Decimal("0"),
                            "Products",
                            Decimal("391000000000"),
                            "rule:ixbrl-10k:v1",
                            Decimal("0.95"),
                            "accession=0000320193-24-000123",
                        )
                    ]
                )
            if "latest_revenue_period_end" in low:
                return _Res([(320193, date(2025, 9, 27))])
            if "from mart.entity_identity" in low:
                return _Res([("issuer:aapl", "AAPL")])
            if low.startswith("insert into mart.issuer_theme_purity"):
                assert isinstance(params, tuple)
                self.inserted.append(params)
            return _Res([])

    class _Classification:
        extractor = "model:test"
        verdicts = [True]

    monkeypatch.setattr(theme_purity.llm, "classify_segments", lambda *_a, **_k: _Classification())

    conn = _FakeConn()
    theme_def = THEMES["semiconductors"]
    theme_purity.materialize_theme_purity(
        conn,  # type: ignore[arg-type]
        run_id=run_id,
        cutoff=cutoff,
        themes=(theme_def,),
        tickers={"issuer:aapl": "AAPL"},
        persist_invocations=False,
    )
    assert len(conn.inserted) == 1
    row = conn.inserted[0]
    assert row[18] == ["stale_period"]
    assert row[20] == "stale"
    assert row[21] == "degraded"
