"""Regression tests for #1743: get_fund_valuations must emit one row per holding across multiple served heads."""

from __future__ import annotations

import uuid
from typing import Any

import psycopg
import pytest
from llm_service.services import entities_service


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
    assert calls[0][1] == ("capture-run:" + "a" * 64, "capture-run:" + "a" * 64)


@pytest.mark.deps
def test_get_fund_valuations_deduplicates_decisions_across_served_heads() -> None:
    """Fails if joining multiple served_head decisions duplicates fund holding rows."""
    from truealpha_runtime.mart_refresh import refresh_mart_materialized_views
    from truealpha_runtime.testing import isolated_test_database

    fund_uuid = uuid.uuid5(uuid.NAMESPACE_DNS, "fund.dedup.qqq")
    issuer_uuid = uuid.uuid5(uuid.NAMESPACE_DNS, "issuer.dedup.goog")
    consol_run_id = "capture-run:fund_consolidation:" + "c" * 64
    topt_run_id = "capture-run:" + "1" * 64
    qqq_run_id = "capture-run:" + "2" * 64
    sp500_run_id = "capture-run:" + "3" * 64

    with isolated_test_database("holdings_dedup") as db:
        db_url = str(db)
        with psycopg.connect(db_url) as conn:
            # Seed fund + issuer entities and aliases so materialized holdings views resolve ticker & CIK.
            conn.execute(
                "insert into staging.entities (entity_id, kind, mint_rule, minted_by, birth_scheme, birth_value) "
                "values (%s, 'etf', 'uuidv5:v1', 'test-dedup', 'cik', '0009990001'), "
                "(%s, 'issuer', 'uuidv5:v1', 'test-dedup', 'cik', '0001652044') "
                "on conflict (entity_id) do nothing",
                (fund_uuid, issuer_uuid),
            )
            conn.execute(
                "insert into staging.entity_aliases "
                "(entity_id, scheme, value, valid_from, transaction_time, source, raw_ref, method, confidence, mapping_version) "
                "values "
                "(%s, 'name', 'Invesco QQQ', '2026-01-01', '2026-01-01T00:00:00Z', 'test', 'ref1', 'asserted', 1, 'v1'), "
                "(%s, 'mic-ticker', 'XNAS:GOOG', '2026-01-01', '2026-01-01T00:00:00Z', 'test', 'ref2', 'asserted', 1, 'v1'), "
                "(%s, 'cik', '0001652044', '2026-01-01', '2026-01-01T00:00:00Z', 'test', 'ref3', 'asserted', 1, 'v1'), "
                "(%s, 'isin', 'US02079K1079', '2026-01-01', '2026-01-01T00:00:00Z', 'test', 'ref4', 'asserted', 1, 'v1')",
                (fund_uuid, issuer_uuid, issuer_uuid, issuer_uuid),
            )
            conn.execute(
                "insert into staging.fund_holding_facts "
                "(fund_id, holding_id, holding_name, report_period, transaction_time, recorded_at, cusip, isin, "
                "value_usd, percent_of_net_assets, confidence, raw_ref) "
                "values (%s, %s, 'Alphabet Inc', '2026-09-30', '2026-09-30T00:00:00Z', '2026-09-30T01:00:00Z', "
                "'02079K107', 'US02079K1079', 1000000, 5.25, 0.99, 'raw:nport:1')",
                (fund_uuid, issuer_uuid),
            )

            # Seed capture campaign & schedule prerequisites for strategy_run_capture_bindings.
            camp_id = f"capture-campaign:{'d' * 64}"
            sp_id = f"schedule-policy:{'e' * 64}"
            scope_id = f"capture-scope:{'f' * 64}"
            conn.execute(
                "insert into raw.capture_campaigns (campaign_id, content_sha256, policy_id, environment, cutoff, cutoff_canonical, universe_refs) "
                "values (%s, %s, 'test.policy:v1', 'local_test', '2026-09-30T00:00:00Z', '2026-09-30T00:00:00Z', '[]'::jsonb)",
                (camp_id, "d" * 64),
            )
            conn.execute(
                "insert into raw.capture_schedule_policies "
                "(schedule_policy_id, content_sha256, policy_version, demanded_cadence, provider_availability_cadence, freshness_max_age, retry_policy, payload) "
                "values (%s, %s, 'test-policy:v1', interval '1 day', 'manual-only:v1', interval '30 days', '{}'::jsonb, '{}'::jsonb)",
                (sp_id, "e" * 64),
            )

            # Seed 3 active non-canary served heads + 1 fund_consolidation head, each with strategy decisions for GOOG.
            runs = [
                (
                    "universe:fund_consolidation-us-2026-09-30",
                    consol_run_id,
                    "c",
                    "1 hour",
                    "strategy-run:" + "c" * 64,
                    "c" * 64,
                    "0.42",
                    "2026-09-30T00:00:00Z",
                ),
                (
                    "universe:topt-us-2026-09-30",
                    topt_run_id,
                    "1",
                    "4 hours",
                    "strategy-run:" + "1" * 64,
                    "1" * 64,
                    "0.11",
                    "2026-09-28T00:00:00Z",
                ),
                (
                    "universe:qqq-us-2026-09-30",
                    qqq_run_id,
                    "2",
                    "2 hours",
                    "strategy-run:" + "2" * 64,
                    "2" * 64,
                    "0.33",
                    "2026-09-29T00:00:00Z",
                ),
                (
                    "universe:sp500-us-2026-09-30",
                    sp500_run_id,
                    "3",
                    "3 hours",
                    "strategy-run:" + "3" * 64,
                    "3" * 64,
                    "0.22",
                    "2026-09-29T00:00:00Z",
                ),
            ]
            for seq, (uid, cid, digit, age, srun, ssha, gap, cut) in enumerate(runs, start=1):
                csha = digit * 64
                conn.execute(
                    "insert into staging.evidence_nodes (node_id, kind, content_sha256, valid_from, transaction_time, recorded_at) "
                    "values (%s, 'capture_run', %s, '2026-09-30', now(), now())",
                    (cid, csha),
                )
                conn.execute(
                    "insert into raw.capture_runs (run_id, campaign_id, run_sequence, schedule_policy_id, capture_scope_id, content_sha256) "
                    "values (%s, %s, %s, %s, %s, %s)",
                    (cid, camp_id, seq, sp_id, scope_id, csha),
                )
                conn.execute(
                    "insert into mart.current_pointer (pointer_id, content_sha256, environment, universe_id, "
                    "universe_version, factor_id, target_run_id, sequence, previous_run_id, advanced_at) "
                    "values (%s, %s, (select environment from mart.environment_identity), %s, 'v1', 'f', %s, 0, null, "
                    "now() - %s::interval)",
                    (f"current-pointer:{digit * 64}", csha, uid, cid, age),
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
    # The consolidation run matches scope.capture_run_id = join_run_id (priority_rank = 0), so 0.42 wins cleanly.
    assert holdings[0].valuation_gap == "0.42"
