"""Regression tests for #1743: get_fund_valuations must emit one row per holding across multiple served heads."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from llm_service.services import entities_service

pytestmark = pytest.mark.deps


def test_get_fund_valuations_passes_join_run_id_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Smoke unit check: lines_sql binds join_run_id for priority ranking and scope filtering."""
    calls: list[tuple[str, Any]] = []

    class _FakeCursor:
        def __init__(self) -> None:
            self._rows: list[dict[str, Any]] = []
            self._one: dict[str, Any] | None = None

        def __enter__(self) -> _FakeCursor:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, sql: str, params: Any = None) -> None:
            calls.append((" ".join(sql.split()), params))
            if "from mart.fund_virtual_company" in sql:
                self._rows = [
                    {
                        "fund_id": "etf:QQQ",
                        "fund_name": "Invesco QQQ",
                        "cutoff": "2026-09-30T00:00:00Z",
                        "valued_weight_pct": "5.00",
                        "weighted_valuation_gap": "0.25",
                        "valuation_basis": "price_to_sales",
                        "valued_lines": 1,
                        "confidence": "0.9",
                        "reason_codes": [],
                    }
                ]
            elif "from mart.fund_holdings_coverage" in sql:
                self._rows = [{"fund_id": "etf:QQQ", "total_weight_pct": "5.00", "resolved_weight_pct": "5.00"}]
            else:
                self._rows = [
                    {
                        "fund_id": "etf:QQQ",
                        "fund_name": "Invesco QQQ",
                        "report_period": "2026-09-30",
                        "holding_name": "Alphabet Inc",
                        "ticker": "GOOG",
                        "weight_pct": "5.00",
                        "current_ps": "6.0",
                        "target_ps_midpoint": "7.5",
                        "current_pgp": None,
                        "target_pgp_midpoint": None,
                        "valuation_gap": "0.25",
                        "tier": "A",
                        "availability": "selected",
                    }
                ]

        def fetchall(self) -> list[dict[str, Any]]:
            return self._rows

        def fetchone(self) -> dict[str, Any] | None:
            return self._one

    monkeypatch.setattr(
        entities_service, "resolve_governed_head_run_id", lambda _cur, _pred: ("capture-run:" + "a" * 64, None)
    )
    monkeypatch.setattr(entities_service, "with_mart_readonly", lambda fn, **_kwargs: fn(_FakeCursor()))

    resp = entities_service.get_fund_valuations(database_url="postgresql://unused")
    assert len(resp.funds) == 1
    assert len(resp.funds[0].lines) == 1
    assert resp.funds[0].lines[0].ticker == "GOOG"
    assert resp.funds[0].lines[0].valuation_gap == "0.25"
    assert calls[0][1] == ("capture-run:" + "a" * 64,)
    assert any("mart.fund_holdings_valuation_by_run" in sql for sql, _ in calls)
    assert any("mart.fund_holdings_coverage_by_run" in sql and p == ("capture-run:" + "a" * 64,) for sql, p in calls)


@pytest.mark.deps
def test_get_fund_valuations_deduplicates_decisions_across_served_heads() -> None:
    """Fails if joining multiple served_head decisions duplicates fund holding rows."""
    from truealpha_runtime.mart_refresh import refresh_mart_materialized_views
    from truealpha_runtime.testing import isolated_test_database

    with isolated_test_database("holdings_dedup") as db:
        db_url = str(db)
        with psycopg.connect(db_url) as conn:
            # Mint fund + issuer entities via DB helper so birth alias validation passes cleanly.
            fund_row = conn.execute(
                "select staging.entity_mint('fund', 'sec-series', 'S000999001', 'test-dedup')"
            ).fetchone()
            issuer_row = conn.execute(
                "select staging.entity_mint('issuer', 'cik', '0001652044', 'test-dedup')"
            ).fetchone()
            assert fund_row is not None and issuer_row is not None
            fund_uuid, issuer_uuid = fund_row[0], issuer_row[0]

            conn.execute(
                "insert into staging.entity_aliases "
                "(entity_id, scheme, value, valid_from, transaction_time, source, raw_ref, method, confidence, mapping_version) "
                "values "
                "(%s, 'sec-series', 'S000999001', '2026-01-01', '2026-01-01T00:00:00Z', 'test', 'ref0', 'asserted', 1, 'v1'), "
                "(%s, 'name', 'Invesco QQQ', '2026-01-01', '2026-01-01T00:00:00Z', 'test', 'ref1', 'asserted', 1, 'v1'), "
                "(%s, 'cik', '0001652044', '2026-01-01', '2026-01-01T00:00:00Z', 'test', 'ref2', 'asserted', 1, 'v1'), "
                "(%s, 'ticker', 'GOOG', '2026-01-01', '2026-01-01T00:00:00Z', 'test', 'ref3', 'asserted', 1, 'v1'), "
                "(%s, 'name', 'Alphabet Inc', '2026-01-01', '2026-01-01T00:00:00Z', 'test', 'ref4', 'asserted', 1, 'v1')",
                (fund_uuid, fund_uuid, issuer_uuid, issuer_uuid, issuer_uuid),
            )
            conn.execute(
                "insert into staging.fund_holding_facts "
                "(fund_id, holding_id, holding_name, report_period, transaction_time, recorded_at, cusip, isin, "
                "value_usd, percent_of_net_assets, confidence, raw_ref) "
                "values (%s, %s, 'Alphabet Inc', '2026-09-30', '2026-09-30T00:00:00Z', '2026-09-30T01:00:00Z', "
                "'02079K107', 'US02079K1079', 1000000, 5.25, 0.99, 'raw:nport:1')",
                (fund_uuid, issuer_uuid),
            )

            camp_payload = {
                "campaign_policy_id": "test.policy:v1",
                "environment": "local_test",
                "cutoff": "2026-09-30T00:00:00Z",
                "universe_refs": [
                    {
                        "content_sha256": "d" * 64,
                        "universe_id": "universe:qqq-us-2026-09-30",
                        "universe_version": "2026-09-30",
                    }
                ],
            }
            camp_row = conn.execute(
                "select 'capture-campaign:' || raw.canonical_sha256(jsonb_build_object('kind', 'capture-campaign', 'identity', %s::jsonb)), "
                "raw.canonical_sha256(%s::jsonb)",
                (json.dumps(camp_payload), json.dumps(camp_payload)),
            ).fetchone()
            assert camp_row is not None
            camp_id, camp_sha = camp_row
            sp_id = f"schedule-policy:{'e' * 64}"
            scope_id = f"capture-scope:{'f' * 64}"
            conn.execute(
                "insert into raw.capture_campaigns (campaign_id, content_sha256, policy_id, environment, cutoff, cutoff_canonical, universe_refs) "
                "values (%s, %s, 'test.policy:v1', 'local_test', '2026-09-30T00:00:00Z', '2026-09-30T00:00:00Z', %s::jsonb)",
                (camp_id, camp_sha, json.dumps(camp_payload["universe_refs"])),
            )
            conn.execute(
                "insert into raw.capture_schedule_policies "
                "(schedule_policy_id, content_sha256, policy_version, demanded_cadence, provider_availability_cadence, freshness_max_age, retry_policy, payload) "
                "values (%s, %s, 'test-policy:v1', interval '1 day', 'manual-only:v1', interval '30 days', '{}'::jsonb, '{}'::jsonb)",
                (sp_id, "e" * 64),
            )

            # Seed 3 active non-canary served heads (qqq is the fund_consolidation head -> join_run_id).
            runs = [
                (
                    "universe:qqq-us-2026-09-30",
                    "1",
                    "1 hour",
                    "strategy-run:" + "1" * 64,
                    "1" * 64,
                    "0.42",
                    "2026-09-30T00:00:00Z",
                ),
                (
                    "universe:topt-us-2026-09-30",
                    "2",
                    "4 hours",
                    "strategy-run:" + "2" * 64,
                    "2" * 64,
                    "0.11",
                    "2026-09-28T00:00:00Z",
                ),
                (
                    "universe:sp500-us-2026-09-30",
                    "3",
                    "2 hours",
                    "strategy-run:" + "3" * 64,
                    "3" * 64,
                    "0.22",
                    "2026-09-29T00:00:00Z",
                ),
            ]
            for seq, (uid, digit, age, srun, ssha, gap, cut) in enumerate(runs, start=1):
                run_payload = {
                    "campaign_id": camp_id,
                    "run_sequence": seq,
                    "schedule_policy_id": sp_id,
                    "capture_scope_id": scope_id,
                }
                cap_row = conn.execute(
                    "select 'capture-run:' || raw.canonical_sha256(jsonb_build_object('kind', 'capture-run', 'identity', %s::jsonb)), "
                    "raw.canonical_sha256(%s::jsonb)",
                    (json.dumps(run_payload), json.dumps(run_payload)),
                ).fetchone()
                assert cap_row is not None
                cid, csha = cap_row
                conn.execute(
                    "insert into staging.evidence_nodes (node_id, kind, content_sha256, valid_from, transaction_time, recorded_at) "
                    "values (%s, 'capture_run', %s, '2026-09-30', now(), now())",
                    (cid, cid.split(":", 1)[1]),
                )
                conn.execute(
                    "insert into raw.capture_runs (run_id, campaign_id, run_sequence, schedule_policy_id, capture_scope_id, content_sha256) "
                    "values (%s, %s, %s, %s, %s, %s)",
                    (cid, camp_id, seq, sp_id, scope_id, csha),
                )
                conn.execute(
                    "insert into mart.current_pointer (pointer_id, content_sha256, environment, universe_id, "
                    "universe_version, factor_id, target_run_id, sequence, previous_run_id, advanced_at) "
                    "values (%s, %s, (select environment from mart.environment_identity), %s, 'v1', 'gross_profit_per_employee', %s, 0, null, "
                    "now() - %s::interval)",
                    (f"current-pointer:{digit * 64}", digit * 64, uid, cid, age),
                )
                conn.execute(
                    "insert into mart.strategy_runs (strategy_run_id, content_sha256, strategy_key, strategy_version, "
                    "definition_content_sha256, corpus_sha256, claim_ceiling, executed_at) "
                    "values (%s, %s, 'large_model_value_v0', '1.0.0', %s, %s, 'preview', %s)",
                    (srun, ssha, "a" * 64, "b" * 64, cut),
                )
                conn.execute(
                    "insert into mart.strategy_run_capture_bindings (capture_run_id, strategy_run_id, bound_by) values (%s, %s, 'tick')",
                    (cid, srun),
                )
                conn.execute(
                    "insert into mart.strategy_decisions (strategy_decision_id, content_sha256, strategy_run_id, issuer_id, "
                    "cutoff_at, capital_adjusted_labor_efficiency, tier, current_price_to_sales, target_price_to_sales, "
                    "valuation_gap, eligible, outcome, rank, target_weight) "
                    "values (%s, %s, %s, %s, %s, '10', 'tech', '2', '4', %s, true, 'selected', 1, '1.0')",
                    (f"strategy-decision:{ssha}", ssha, srun, str(issuer_uuid), cut, gap),
                )
            conn.commit()
            refresh_mart_materialized_views(conn, concurrently=False)

        resp = entities_service.get_fund_valuations(database_url=db_url)

    assert len(resp.funds) == 1
    holdings = resp.funds[0].lines
    assert len(holdings) == 1, f"Expected 1 deduplicated holding row, got {len(holdings)}: {holdings}"
    assert holdings[0].holding_name == "Alphabet Inc"
    assert holdings[0].ticker == "GOOG"
    # The QQQ fund_consolidation run matches scope.capture_run_id = join_run_id (priority_rank = 0), so 0.42 wins cleanly.
    assert holdings[0].valuation_gap == "0.42"


@pytest.mark.deps
def test_rc4_fund_holdings_views_isolate_run_id_without_future_vintage_leakage() -> None:
    """CF-8 / RC4: Pinning fund_holdings_coverage_by_run and valuation_by_run isolates run_1 from newer run_2."""
    from truealpha_runtime.mart_refresh import refresh_mart_materialized_views
    from truealpha_runtime.testing import isolated_test_database

    with isolated_test_database("rc4_run_pin") as db:
        db_url = str(db)
        with psycopg.connect(db_url) as conn:
            fund_uuid = conn.execute(
                "select staging.entity_mint('fund', 'sec-series', 'S000999002', 'rc4-test')"
            ).fetchone()[0]  # type: ignore[index]
            i1 = conn.execute("select staging.entity_mint('issuer', 'cik', '0001652044', 'rc4-test')").fetchone()[0]  # type: ignore[index]
            i2 = conn.execute("select staging.entity_mint('issuer', 'cik', '0000320193', 'rc4-test')").fetchone()[0]  # type: ignore[index]
            conn.execute(
                "insert into staging.entity_aliases "
                "(entity_id, scheme, value, valid_from, transaction_time, source, raw_ref, method, confidence, mapping_version) "
                "values "
                "(%s, 'sec-series', 'S000999002', '2026-01-01', '2026-01-01T00:00:00Z', 'test', 'r0', 'asserted', 1, 'v1'), "
                "(%s, 'name', 'RC4 Test ETF', '2026-01-01', '2026-01-01T00:00:00Z', 'test', 'r1', 'asserted', 1, 'v1'), "
                "(%s, 'cik', '0001652044', '2026-01-01', '2026-01-01T00:00:00Z', 'test', 'r2', 'asserted', 1, 'v1'), "
                "(%s, 'cik', '0000320193', '2026-01-01', '2026-01-01T00:00:00Z', 'test', 'r3', 'asserted', 1, 'v1')",
                (fund_uuid, fund_uuid, i1, i2),
            )
            conn.execute(
                "insert into staging.fund_holding_facts "
                "(fund_id, holding_id, holding_name, report_period, transaction_time, recorded_at, cusip, isin, "
                "value_usd, percent_of_net_assets, confidence, raw_ref) values "
                "(%s, %s, 'Older Run Holding', '2026-06-30', '2026-06-30T00:00:00Z', '2026-06-30T01:00:00Z', '02079K107', 'US02079K1079', 500, 10.0, 0.99, 'raw:1'), "
                "(%s, %s, 'Newer Run Holding', '2026-09-30', '2026-09-30T00:00:00Z', '2026-09-30T01:00:00Z', '037833100', 'US0378331005', 900, 20.0, 0.99, 'raw:2')",
                (fund_uuid, i1, fund_uuid, i2),
            )
            sp_id = f"schedule-policy:{'e' * 64}"
            scope_id = f"capture-scope:{'f' * 64}"
            conn.execute(
                "insert into raw.capture_schedule_policies "
                "(schedule_policy_id, content_sha256, policy_version, demanded_cadence, provider_availability_cadence, freshness_max_age, retry_policy, payload) "
                "values (%s, %s, 'test-policy:v1', interval '1 day', 'manual-only:v1', interval '30 days', '{}'::jsonb, '{}'::jsonb)",
                (sp_id, "e" * 64),
            )
            run_ids: list[str] = []
            for seq, cutoff in enumerate(("2026-06-30T00:00:00Z", "2026-09-30T00:00:00Z"), start=1):
                cpay = {
                    "campaign_policy_id": f"rc4.policy:{seq}",
                    "environment": "local_test",
                    "cutoff": cutoff,
                    "universe_refs": [
                        {
                            "content_sha256": "d" * 64,
                            "universe_id": "universe:qqq-us-2026-09-30",
                            "universe_version": "2026-09-30",
                        }
                    ],
                }
                crow = conn.execute(
                    "select 'capture-campaign:' || raw.canonical_sha256(jsonb_build_object('kind', 'capture-campaign', 'identity', %s::jsonb)), raw.canonical_sha256(%s::jsonb)",
                    (json.dumps(cpay), json.dumps(cpay)),
                ).fetchone()
                assert crow is not None
                camp_id, camp_sha = crow
                conn.execute(
                    "insert into raw.capture_campaigns (campaign_id, content_sha256, policy_id, environment, cutoff, cutoff_canonical, universe_refs) "
                    "values (%s, %s, %s, 'local_test', %s::timestamptz, %s, %s::jsonb)",
                    (camp_id, camp_sha, f"rc4.policy:{seq}", cutoff, cutoff, json.dumps(cpay["universe_refs"])),
                )
                rpay = {
                    "campaign_id": camp_id,
                    "run_sequence": seq,
                    "schedule_policy_id": sp_id,
                    "capture_scope_id": scope_id,
                }
                rrow = conn.execute(
                    "select 'capture-run:' || raw.canonical_sha256(jsonb_build_object('kind', 'capture-run', 'identity', %s::jsonb)), raw.canonical_sha256(%s::jsonb)",
                    (json.dumps(rpay), json.dumps(rpay)),
                ).fetchone()
                assert rrow is not None
                conn.execute(
                    "insert into raw.capture_runs (run_id, campaign_id, run_sequence, schedule_policy_id, capture_scope_id, content_sha256) "
                    "values (%s, %s, %s, %s, %s, %s)",
                    (rrow[0], camp_id, seq, sp_id, scope_id, rrow[1]),
                )
                run_ids.append(str(rrow[0]))
            conn.commit()
            refresh_mart_materialized_views(conn, concurrently=False)

            run1_rows = conn.execute(
                "select holding_name, report_period::text from mart.fund_holdings_valuation_by_run where run_id = %s",
                (run_ids[0],),
            ).fetchall()
            run2_rows = conn.execute(
                "select holding_name, report_period::text from mart.fund_holdings_valuation_by_run where run_id = %s",
                (run_ids[1],),
            ).fetchall()
            cov1 = conn.execute(
                "select total_weight_pct::text from mart.fund_holdings_coverage_by_run where run_id = %s",
                (run_ids[0],),
            ).fetchone()
            assert run1_rows == [("Older Run Holding", "2026-06-30")]
            assert run2_rows == [("Newer Run Holding", "2026-09-30")]
            assert cov1 is not None and Decimal(cov1[0]) == Decimal("10")
