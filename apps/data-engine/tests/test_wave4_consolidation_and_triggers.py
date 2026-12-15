"""Falsifiable Wave 4 data-engine tests for M4 targets, M5 cross-head consolidation, and backtest triggers."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import dagster as dg
import pytest
from data_engine.datahub.analyst_ratings import AnalystRatingItem, materialize_analyst_ratings
from data_engine.datahub.capture_core import fund_consolidation
from data_engine.lanes import triggers
from data_engine.lanes.backtest import BACKTEST_JOB_NAME

pytestmark = pytest.mark.deps


def test_fund_consolidation_sql_reads_served_heads_and_virtual_leaves() -> None:
    sql = fund_consolidation._LINES_SQL
    assert "from mart.served_head sh" in sql
    assert "core.revenue" in sql
    assert "core.gross_profit" in sql
    assert "core.employees" in sql
    assert "core.gppe" in sql
    assert "mart.capture_issuer_lineage" not in sql
    assert "staging.core_snapshots" in sql
    assert "staging.core_snapshot_members" in sql
    assert "mart.strategy_run_capture_bindings" in sql
    assert "mart.governed_strategy_run" in sql
    assert "coalesce(m.factor_input ->> 'operating_branch', 'non_financial')" in sql.lower()
    assert "vintage_holdings as materialized" in sql
    assert "winning_match as materialized" in sql
    assert "winning_metrics as materialized" in sql


def test_materialize_analyst_ratings_persists_target_price_and_track_record() -> None:
    executed: list[tuple[str, Any]] = []

    class _FakeCur:
        def execute(self, sql: str, params: Any = None) -> None:
            executed.append((sql, params))

        def fetchone(self) -> tuple[bool]:
            return (True,)

        def __enter__(self) -> _FakeCur:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class _FakeConn:
        def cursor(self) -> _FakeCur:
            return _FakeCur()

        def execute(self, sql: str, params: Any = None) -> None:
            executed.append((sql, params))

    cutoff = datetime(2026, 4, 1, tzinfo=UTC)
    written = materialize_analyst_ratings(
        _FakeConn(),  # type: ignore[arg-type]
        run_id="capture-run:" + "a" * 64,
        cutoff=cutoff,
        ratings_data=[
            {
                "issuer_id": "11111111-1111-1111-1111-111111111111",
                "ratings": [
                    AnalystRatingItem(
                        analyst_id="a1",
                        rating=5,
                        target_price=Decimal("180"),
                        confidence=Decimal("0.85"),
                        knowable_at=datetime(2026, 1, 1, tzinfo=UTC),
                        outcome_end=datetime(2026, 3, 1, tzinfo=UTC),
                        realized_return=Decimal("0.15"),
                    )
                ],
            }
        ],
    )
    assert written == 1
    insert_sql, insert_params = next((s, p) for s, p in executed if "insert into mart.issuer_analyst_ratings" in s)
    assert "target_price" in insert_sql
    assert "track_record_score" in insert_sql
    assert Decimal("180.0000") in insert_params
    assert Decimal("1") in insert_params


def test_pipeline_trigger_sensor_dispatches_nightly_backtest(monkeypatch: pytest.MonkeyPatch) -> None:
    dedupe = str(uuid.uuid4())
    executed_at = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
    updates: list[Any] = []

    class _FakeRes:
        def __init__(self, rows: list[Any]) -> None:
            self._rows = rows

        def fetchall(self) -> list[Any]:
            return self._rows

    class _FakeConn:
        def execute(self, sql: str, params: Any = None) -> _FakeRes:
            if "from ops.pipeline_trigger_requests" in sql:
                return _FakeRes(
                    [
                        (
                            42,
                            executed_at,
                            dedupe,
                            BACKTEST_JOB_NAME,
                            False,
                            {
                                "definition_resource": "large_model_value_v0_definition_1_1_0.json",
                                "release_manifest_id": "release-manifest:test-bt",
                                "exploratory": True,
                                "start_cutoff": "2024-01-01T00:00:00Z",
                            },
                        )
                    ]
                )
            if "update ops.pipeline_trigger_requests" in sql:
                updates.append(params)
            return _FakeRes([])

        def commit(self) -> None:
            return None

        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(triggers, "consume_head_rollback_requests", lambda _c: [])
    monkeypatch.setattr(triggers.db, "connect", lambda: _FakeConn())

    reqs = list(triggers.pipeline_trigger_sensor(dg.build_sensor_context()))
    assert len(reqs) == 1
    assert reqs[0].job_name == BACKTEST_JOB_NAME
    assert reqs[0].run_key == f"manual:{dedupe}"
    op_cfg = reqs[0].run_config["ops"]["run_nightly_backtest_op"]["config"]
    assert op_cfg["executed_at"] == executed_at.isoformat()
    assert op_cfg["definition_resource"] == "large_model_value_v0_definition_1_1_0.json"
    assert op_cfg["release_manifest_id"] == "release-manifest:test-bt"
    assert op_cfg["exploratory"] is True
    assert op_cfg["start_cutoff"] == "2024-01-01T00:00:00Z"
    assert updates == [(f"manual:{dedupe}", 42)]

    from data_engine.lanes.backtest import NightlyBacktestConfig, _backtest_kwargs_from_config

    kwargs = _backtest_kwargs_from_config(NightlyBacktestConfig(**op_cfg))
    assert kwargs["release_manifest_id"] == "release-manifest:test-bt"
    assert kwargs["exploratory"] is True


def test_sensor_targets_include_nightly_backtest_pipeline() -> None:
    target_names = {job.name for job in triggers.pipeline_trigger_sensor.jobs}
    assert BACKTEST_JOB_NAME in target_names


def test_pipeline_trigger_sensor_skips_unknown_job_name(monkeypatch: pytest.MonkeyPatch) -> None:
    dedupe = str(uuid.uuid4())
    executed_at = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
    updates: list[Any] = []

    class _FakeRes:
        def __init__(self, rows: list[Any]) -> None:
            self._rows = rows

        def fetchall(self) -> list[Any]:
            return self._rows

    class _FakeConn:
        def execute(self, sql: str, params: Any = None) -> _FakeRes:
            if "from ops.pipeline_trigger_requests" in sql:
                return _FakeRes([(77, executed_at, dedupe, "nonexistent_pipeline_job", False, {})])
            if "update ops.pipeline_trigger_requests" in sql:
                updates.append(params)
            return _FakeRes([])

        def commit(self) -> None:
            return None

        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(triggers, "consume_head_rollback_requests", lambda _c: [])
    monkeypatch.setattr(triggers.db, "connect", lambda: _FakeConn())

    reqs = list(triggers.pipeline_trigger_sensor(dg.build_sensor_context()))
    assert reqs == []
    assert updates == [(f"invalid:{dedupe}", 77)]


def test_fund_consolidation_load_fund_vintages_executes_set_based_cte_against_postgres() -> None:
    """Verify rewritten _LINES_SQL executes cleanly against Postgres, resolving by listing and CIK + operating_branch."""
    import json

    import psycopg
    from truealpha_runtime.mart_refresh import refresh_mart_materialized_views
    from truealpha_runtime.testing import isolated_test_database

    with isolated_test_database("fund_consolidation_cte") as db_url:
        cutoff = datetime(2026, 6, 30, tzinfo=UTC)
        cap_run = "capture-run:" + "1" * 64
        strat_run = "strategy-run:" + "2" * 64
        snap_sha = "3" * 64
        snap_id = f"topt-core-snapshot:{snap_sha}"
        with psycopg.connect(str(db_url)) as conn:
            conn.execute("set local session_replication_role = replica")
            # Seed two fund holdings: one resolved by listing_id (non_financial), one by CIK fallback (financial)
            fund_uuid = str(
                conn.execute("select staging.entity_mint('fund', 'sec-series', 'S000999002', 'test')").fetchone()[0]
            )
            aapl_ent = str(
                conn.execute(
                    "select staging.entity_mint('issuer', 'legacy-id', 'issuer:cik:0000320193', 'test')"
                ).fetchone()[0]
            )
            jpm_ent = str(
                conn.execute(
                    "select staging.entity_mint('issuer', 'legacy-id', 'issuer:cik:0000019617', 'test')"
                ).fetchone()[0]
            )
            conn.execute(
                "insert into staging.entity_aliases "
                "(entity_id, scheme, value, valid_from, valid_to, transaction_time, source, raw_ref, method, confidence, mapping_version) "
                "values "
                "(%s::uuid, 'cik', '0000320193', '2020-01-01', null, '2020-01-01T00:00:00Z', 'test', 'raw:1', 'asserted', 0.99, 'v1'), "
                "(%s::uuid, 'ticker', 'AAPL', '2020-01-01', null, '2020-01-01T00:00:00Z', 'test', 'raw:1', 'asserted', 0.99, 'v1'), "
                "(%s::uuid, 'cik', '0000019617', '2020-01-01', null, '2020-01-01T00:00:00Z', 'test', 'raw:2', 'asserted', 0.99, 'v1')",
                (aapl_ent, aapl_ent, jpm_ent),
            )
            conn.execute(
                "insert into staging.fund_holding_facts "
                "(fund_id, holding_id, holding_name, isin, cusip, report_period, transaction_time, recorded_at, "
                " percent_of_net_assets, value_usd, balance, confidence, raw_ref) "
                "values "
                "(%s::uuid, %s::uuid, 'Apple Inc', 'US0378331005', '037833100', '2026-06-30', '2026-06-29T00:00:00Z', '2026-06-29T01:00:00Z', "
                " 60.0, 600, 10, 0.95, 'raw:1'), "
                "(%s::uuid, %s::uuid, 'JPMorgan', 'US46625H1005', '46625H100', '2026-06-30', '2026-06-29T00:00:00Z', '2026-06-29T01:00:00Z', "
                " 40.0, 400, 10, 0.95, 'raw:2')",
                (fund_uuid, aapl_ent, fund_uuid, jpm_ent),
            )
            conn.execute(
                "insert into mart.strategy_runs "
                "(strategy_run_id, content_sha256, strategy_key, strategy_version, definition_content_sha256, corpus_sha256, claim_ceiling, executed_at) "
                "values (%s, %s, 'large_model_value_v0', '1.0.0', %s, %s, 'preview', %s)",
                (strat_run, "4" * 64, "5" * 64, "6" * 64, cutoff),
            )
            conn.execute(
                "insert into mart.strategy_run_capture_bindings (capture_run_id, strategy_run_id, bound_by) values (%s, %s, 'tick')",
                (cap_run, strat_run),
            )
            conn.execute(
                "insert into staging.core_snapshots "
                "(snapshot_id, content_sha256, run_id, release_manifest_id, universe_id, universe_version, universe_sha256, cutoff, issuer_count, instrument_count, observation_count, payload) "
                "values (%s, %s, %s, 'rm:1', 'universe:qqq-us-2026-06-30', 'v1', %s, %s, 2, 2, 8, '{}'::jsonb)",
                (snap_id, snap_sha, cap_run, "7" * 64, cutoff),
            )
            conn.execute(
                "insert into staging.core_snapshot_members "
                "(snapshot_id, instrument_id, issuer_id, listing_id, observation_ids, member_sha256, factor_input) "
                "values "
                "(%s, 'inst:aapl', %s, 'listing:xnas:aapl', array['o1','o2','o3','o4'], %s, %s::jsonb), "
                "(%s, 'inst:jpm', %s, 'listing:xnys:jpm-alt', array['o5','o6','o7','o8'], %s, %s::jsonb)",
                (
                    snap_id,
                    aapl_ent,
                    "8" * 64,
                    json.dumps({"operating_branch": "non_financial"}),
                    snap_id,
                    jpm_ent,
                    "9" * 64,
                    json.dumps({"operating_branch": "financial"}),
                ),
            )
            conn.execute(
                "insert into mart.strategy_decisions "
                "(strategy_decision_id, content_sha256, strategy_run_id, issuer_id, cutoff_at, "
                " capital_adjusted_labor_efficiency, tier, current_price_to_sales, target_price_to_sales, "
                " valuation_gap, eligible, outcome, rank, target_weight, availability_status) "
                "values "
                "(%s, %s, %s, %s, %s, '10', 'tech', '2', '4', '0.25', true, 'selected', 1, '0.5', 'available'), "
                "(%s, %s, %s, %s, %s, '12', 'fin', '2', '4', '0.35', true, 'selected', 2, '0.5', 'available')",
                (
                    f"strategy-decision:{'a' * 64}",
                    "a" * 64,
                    strat_run,
                    aapl_ent,
                    cutoff,
                    f"strategy-decision:{'b' * 64}",
                    "b" * 64,
                    strat_run,
                    jpm_ent,
                    cutoff,
                ),
            )
            tree_uuid = str(uuid.uuid4())
            for iid, nkey, val, conf in [
                (aapl_ent, "gppe_uniform_charge_v0", "100.0", "0.90"),
                (aapl_ent, "revenue", "500.0", "0.90"),
                (aapl_ent, "gross_profit", "200.0", "0.90"),
                (aapl_ent, "employees_total", "1000", "0.90"),
                (jpm_ent, "gppe_banking_tce_v1", "80.0", "0.85"),
                (jpm_ent, "revenue", "400.0", "0.85"),
                (jpm_ent, "gross_profit", "160.0", "0.85"),
                (jpm_ent, "employees_total", "800", "0.85"),
            ]:
                conn.execute(
                    "insert into mart.metric_node_values "
                    "(run_id, issuer_id, node_key, node_id, period, value, confidence, availability_status, source_evidence_status, tree_id, tree_version, tree_sha256) "
                    "values (%s, %s, %s, %s::uuid, '2026-06-30', %s, %s, 'available', 'verified', %s::uuid, '1', %s)",
                    (cap_run, iid, nkey, str(uuid.uuid4()), val, conf, tree_uuid, "c" * 64),
                )
            conn.commit()
            refresh_mart_materialized_views(conn, concurrently=False)
            vintages = fund_consolidation.load_fund_vintages(conn, run_id=cap_run, cutoff=cutoff)
            assert len(vintages) == 1
            by_name = {line.holding_name: line for line in vintages[0].lines}
            assert by_name["Apple Inc"].valuation_gap == Decimal("0.25")
            assert by_name["Apple Inc"].gppe == Decimal("100.0")
            assert by_name["Apple Inc"].confidence == Decimal("0.90")
            assert by_name["JPMorgan"].valuation_gap == Decimal("0.35")
            assert by_name["JPMorgan"].gppe == Decimal("80.0")
            assert by_name["JPMorgan"].confidence == Decimal("0.85")
