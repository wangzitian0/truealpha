"""Seed throwaway CI E2E Postgres fixture data (principals, golden runs, entity display, module outputs)."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import bcrypt
import psycopg
from infra2_sdk.storage import Postgres
from truealpha_contracts.environment_contract import load_environment_contract
from truealpha_contracts.execution import AvailabilityStatus
from truealpha_contracts.universes import universes_with_role
from truealpha_runtime.research_cards import (
    XHS_CARD_HEIGHT_PX,
    XHS_CARD_WIDTH_PX,
    CardKind,
    CardSubject,
    ClaimClass,
    ResearchCard,
    render_card_json,
    verify_card_html,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
CANON_PATH = REPO_ROOT / "common/contracts/tests/fixtures/strategy_run_parity.json"
PREVIEW_PATH = REPO_ROOT / "common/runtime/tests/fixtures/strategy_run_preview.v1.json"
E2E_TENANT_ID = "tenant:e2e"
E2E_PRINCIPALS = (
    ("principal:e2e:member", "member@e2e.invalid", "member"),
    ("principal:e2e:admin", "admin@e2e.invalid", "administrator"),
)
PREVIEW_CUTOFF = "2026-03-31T23:59:59Z"
PREVIEW_ISSUERS = {
    "issuer:adm": (
        "11111111-1111-5111-8111-111111111101",
        "issuer:lei:549300ADM00000000001",
        "XNYS:ADM",
        "ADM",
        "Archer-Daniels-Midland",
    ),
    "issuer:ddog": (
        "11111111-1111-5111-8111-111111111102",
        "issuer:lei:549300DDOG0000000002",
        "XNAS:DDOG",
        "DDOG",
        "Datadog",
    ),
    "issuer:jpm": (
        "11111111-1111-5111-8111-111111111103",
        "issuer:lei:549300JPM00000000003",
        "XNYS:JPM",
        "JPM",
        "JPMorgan Chase",
    ),
    "issuer:nice": (
        "11111111-1111-5111-8111-111111111104",
        "issuer:lei:549300NICE0000000004",
        "XNAS:NICE",
        "NICE",
        "NICE Ltd.",
    ),
    "issuer:shop": (
        "11111111-1111-5111-8111-111111111105",
        "issuer:lei:549300SHOP0000000005",
        "XNYS:SHOP",
        "SHOP",
        "Shopify",
    ),
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hex() -> str:
    return secrets.token_hex(32)


def _seed_observation(
    conn: psycopg.Connection,
    *,
    capture_run_id: str,
    schedule_policy_id: str,
    semantic_type: str,
    knowable_at: str,
    payload: dict[str, object],
) -> str:
    obligation_id = f"capture-list-obligation:{_hex()}"
    source_request_id = f"source-request:{_hex()}"
    work_item_id = f"capture-work-item:{_hex()}"
    source_vintage_id = f"source-vintage:{_hex()}"
    observation_id = f"normalized-observation:{_hex()}"
    retryable = ["interrupted", "rate_limited", "server_error", "transport_error"]
    terminal = ["failed", "success", "unavailable", "unchanged"]
    conn.execute(
        "insert into raw.capture_obligations (obligation_id, campaign_id, run_id, list_version_id, subject_kind, subject_id, capture_requirement_id, partition_key, content_sha256) "
        "values (%s, %s, %s, %s, 'listing', 'listing:test:trace', %s, '2026-03-31', %s)",
        (
            obligation_id,
            f"capture-campaign:{_hex()}",
            capture_run_id,
            f"list-version:{_hex()}",
            f"{semantic_type}:v1",
            _hex(),
        ),
    )
    conn.execute(
        "insert into raw.capture_source_requests (source_request_id, content_sha256, source_registry_entry_id, source_policy_id, request_fingerprint_version, canonical_request_sha256, subject_refs, capture_requirement_ids, partition_key, payload) "
        "values (%s, %s, %s, 'source-policy:trace-test-v1', 'trace-test:v1', %s, '[{\"kind\":\"listing\",\"id\":\"listing:test:trace\"}]'::jsonb, %s, '2026-03-31', '{}'::jsonb)",
        (source_request_id, _hex(), f"source-registry-entry:{_hex()}", _hex(), [f"{semantic_type}:v1"]),
    )
    conn.execute(
        "insert into raw.capture_work_items (work_item_id, campaign_id, source_request_id, schedule_policy_id, maximum_attempts, retryable_outcomes, terminal_outcomes, content_sha256, storage_envelope_sha256) "
        "values (%s, %s, %s, %s, 3, %s, %s, %s, %s)",
        (
            work_item_id,
            f"capture-campaign:{_hex()}",
            source_request_id,
            schedule_policy_id,
            retryable,
            terminal,
            _hex(),
            _hex(),
        ),
    )
    conn.execute(
        "insert into raw.capture_obligation_work_bindings (binding_id, obligation_id, work_item_id, content_sha256) values (%s, %s, %s, %s)",
        (f"capture-obligation-work-binding:{_hex()}", obligation_id, work_item_id, _hex()),
    )
    conn.execute(
        "insert into raw.capture_source_vintages (source_vintage_id, content_sha256, source_request_id, source_record_id, raw_object_id, raw_fetch_id, payload) values (%s, %s, %s, 'trace-test-record', %s, 1, '{}'::jsonb)",
        (source_vintage_id, _hex(), source_request_id, f"raw-object:{_hex()}"),
    )
    conn.execute(
        "insert into staging.capture_normalized_observations (observation_id, content_sha256, capture_obligation_id, source_vintage_id, semantic_type, semantic_version, subject_kind, subject_id, valid_from, knowable_at, parser_version, mapping_version, normalized_payload_sha256, is_restatement, confidence, freshness_state, payload, recorded_at) "
        "values (%s, %s, %s, %s, %s, 'v1', 'listing', 'listing:test:trace', %s::timestamptz, %s::timestamptz, 'trace-test-parser:v1', 'trace-test-mapping:v1', %s, false, 0.85, 'fresh', '{}'::jsonb, %s::timestamptz + interval '1 day')",
        (
            observation_id,
            _hex(),
            obligation_id,
            source_vintage_id,
            semantic_type,
            knowable_at,
            knowable_at,
            _hex(),
            knowable_at,
        ),
    )
    conn.execute(
        "insert into staging.capture_observation_obligations (capture_obligation_id, observation_id) values (%s, %s)",
        (obligation_id, observation_id),
    )
    conn.execute(
        "insert into staging.capture_observation_payloads (observation_id, normalized_payload_sha256, normalized_payload) values (%s, %s, %s::jsonb)",
        (observation_id, _hex(), json.dumps(payload)),
    )
    return observation_id


def _ensure_e2e_governed_head(
    conn: psycopg.Connection,
    capture_run_id: str,
    *,
    universe_id: str = "universe:topt-us-2026-03-31",
    universe_version: str = "2026-03-31",
) -> None:
    env_row = conn.execute("select environment from mart.environment_identity").fetchone()
    env_name = str(env_row[0]) if env_row else "production"
    camp_id = f"capture-campaign:{_sha(f'e2e-campaign:{capture_run_id}')}"
    conn.execute(
        "insert into raw.capture_campaigns (campaign_id, content_sha256, policy_id, environment, cutoff, cutoff_canonical, universe_refs) "
        "values (%s, %s, 'e2e-seed:v1', %s, %s::timestamptz, %s, %s::jsonb) on conflict (campaign_id) do nothing",
        (
            camp_id,
            _sha(f"e2e-campaign:{capture_run_id}"),
            env_name,
            PREVIEW_CUTOFF,
            PREVIEW_CUTOFF,
            json.dumps(
                [
                    {
                        "universe_id": universe_id,
                        "universe_version": universe_version,
                        "content_sha256": _sha(f"e2e-u:{universe_id}"),
                    }
                ]
            ),
        ),
    )
    conn.execute(
        "insert into raw.capture_runs (run_id, campaign_id, run_sequence, schedule_policy_id, capture_scope_id, content_sha256) "
        "values (%s, %s, 1, %s, %s, %s) on conflict (run_id) do nothing",
        (
            capture_run_id,
            camp_id,
            f"schedule-policy:{_sha(f'e2e-sp:{capture_run_id}')}",
            f"capture-scope:{_sha(f'e2e-scope:{capture_run_id}')}",
            capture_run_id.split(":", 1)[1],
        ),
    )
    conn.execute(
        "insert into staging.evidence_nodes (node_id, kind, content_sha256, valid_from, transaction_time, recorded_at) "
        "values (%s, 'capture_run', %s, '2026-03-31', now(), now()) on conflict (node_id) do nothing",
        (capture_run_id, capture_run_id.split(":", 1)[1]),
    )
    existing_ptr = conn.execute(
        "select 1 from mart.current_pointer where environment = (select environment from mart.environment_identity) "
        "and universe_id = %s and factor_id = 'gross_profit_per_employee' and target_run_id = %s limit 1",
        (universe_id, capture_run_id),
    ).fetchone()
    if existing_ptr:
        return
    next_seq_row = conn.execute(
        "select coalesce(max(sequence), -1) + 1 from mart.current_pointer "
        "where environment = (select environment from mart.environment_identity) "
        "and universe_id = %s and universe_version = %s and factor_id = 'gross_profit_per_employee'",
        (universe_id, universe_version),
    ).fetchone()
    next_seq = int(next_seq_row[0]) if next_seq_row else 0
    prev_row = conn.execute(
        "select target_run_id from mart.current_pointer_head "
        "where environment = (select environment from mart.environment_identity) "
        "and universe_id = %s and universe_version = %s and factor_id = 'gross_profit_per_employee'",
        (universe_id, universe_version),
    ).fetchone()
    prev_run_id = str(prev_row[0]) if prev_row and next_seq > 0 else None
    if next_seq > 0 and prev_run_id == capture_run_id:
        return
    ptr_sha = _sha(f"e2e-pointer:{capture_run_id}:{next_seq}")
    conn.execute(
        "insert into mart.current_pointer (pointer_id, content_sha256, environment, universe_id, "
        "universe_version, factor_id, target_run_id, sequence, previous_run_id, advanced_at) "
        "values (%s, %s, (select environment from mart.environment_identity), %s, "
        "%s, 'gross_profit_per_employee', %s, %s, %s, now()) on conflict (pointer_id) do nothing",
        (f"current-pointer:{ptr_sha}", ptr_sha, universe_id, universe_version, capture_run_id, next_seq, prev_run_id),
    )


def _seed_trace_lineage(
    conn: psycopg.Connection, preview_run_id: str, executed_at: str, first_selected_entity_id: str
) -> str:
    existing = conn.execute(
        "select capture_run_id from mart.strategy_run_capture_bindings where strategy_run_id = %s limit 1",
        (preview_run_id,),
    ).fetchone()
    if existing:
        capture_run_id = str(existing[0])
        _ensure_e2e_governed_head(conn, capture_run_id)
        return capture_run_id
    snapshot_sha = _sha(f"e2e-preview-snapshot:{preview_run_id}")
    snapshot_id = f"topt-core-snapshot:{snapshot_sha}"
    capture_run_id = f"capture-run:{_hex()}"
    schedule_policy_id = f"schedule-policy:{_hex()}"
    strategy_universe = f"{load_environment_contract().record(universes_with_role('strategy')[0]).id_prefix}seed"
    conn.execute(
        "insert into staging.core_snapshots (snapshot_id, content_sha256, run_id, release_manifest_id, universe_id, universe_version, universe_sha256, cutoff, issuer_count, instrument_count, observation_count, payload, created_at) "
        "values (%s, %s, %s, %s, %s, 'v1', %s, %s::timestamptz, %s, %s, %s, '{}'::jsonb, %s::timestamptz) on conflict (snapshot_id) do nothing",
        (
            snapshot_id,
            snapshot_sha,
            capture_run_id,
            f"release-manifest:{_hex()}",
            strategy_universe,
            _hex(),
            PREVIEW_CUTOFF,
            len(PREVIEW_ISSUERS),
            len(PREVIEW_ISSUERS),
            4 * len(PREVIEW_ISSUERS),
            executed_at,
        ),
    )
    conn.execute(
        "insert into raw.capture_schedule_policies (schedule_policy_id, content_sha256, policy_version, demanded_cadence, provider_availability_cadence, freshness_max_age, retry_policy, payload) "
        "values (%s, %s, 'trace-test:v1', interval '1 day', 'manual-only:v1', interval '30 days', '{}'::jsonb, '{}'::jsonb)",
        (schedule_policy_id, _hex()),
    )
    matched = next((v for v in PREVIEW_ISSUERS.values() if v[0] == first_selected_entity_id), None)
    sym = matched[3].lower() if matched else "adm"
    listing_id, instrument_id = f"listing:xnas:{sym}", f"instrument:{sym}"
    identity = {"issuer_id": first_selected_entity_id, "instrument_id": instrument_id, "listing_id": listing_id}

    def _filing(acc: str, pend: str, filed: str) -> dict[str, object]:
        return {
            "accession": acc,
            "document": None,
            "filed": filed,
            "form": "10-K",
            "fp": "FY",
            "fy": 2025,
            "period_end": pend,
            "statement_form": True,
        }

    obs_ids = sorted(
        [
            _seed_observation(
                conn,
                capture_run_id=capture_run_id,
                schedule_policy_id=schedule_policy_id,
                semantic_type="financial-fact",
                knowable_at="2026-02-03T00:00:00Z",
                payload={
                    **identity,
                    "operating_branch": "non_financial",
                    "currency": "USD",
                    "gross_profit": "210000000",
                    "total_assets": "200000000",
                    "headcount": "100",
                    "revenue": "100000000",
                    "shares_outstanding": "10000000",
                    "pre_provision_profit": None,
                    "vintage": {
                        "gross_profit": _filing("0000320193-26-000010", "2025-12-31", "2026-02-01"),
                        "total_assets": _filing("0000320193-26-000010", "2025-12-31", "2026-02-01"),
                        "revenue": _filing("0000320193-26-000011", "2025-09-30", "2026-01-15"),
                        "shares_outstanding": _filing("0000320193-26-000012", "2025-10-17", "2026-02-03"),
                        "headcount": {
                            "accession": None,
                            "evidence_ref": "annual report p. 4",
                            "filed": None,
                            "knowable_at": "2026-01-20T00:00:00+00:00",
                            "period_end": "2025-06-30",
                            "raw": "raw.fetches:7",
                        },
                    },
                },
            ),
            _seed_observation(
                conn,
                capture_run_id=capture_run_id,
                schedule_policy_id=schedule_policy_id,
                semantic_type="market-price",
                knowable_at="2026-03-30T21:00:00Z",
                payload={**identity, "currency": "USD", "close": "40"},
            ),
            _seed_observation(
                conn,
                capture_run_id=capture_run_id,
                schedule_policy_id=schedule_policy_id,
                semantic_type="listing-identity",
                knowable_at="2026-01-01T00:00:00Z",
                payload={**identity, "ticker": sym.upper()},
            ),
            _seed_observation(
                conn,
                capture_run_id=capture_run_id,
                schedule_policy_id=schedule_policy_id,
                semantic_type="universe-membership",
                knowable_at="2026-01-01T00:00:00Z",
                payload={**identity, "ticker": sym.upper()},
            ),
        ]
    )
    for entity_id, _legacy_id, _mic, ticker, _name in PREVIEW_ISSUERS.values():
        t_sym = ticker.lower()
        member_obs = obs_ids if entity_id == first_selected_entity_id else ["obs:1", "obs:2", "obs:3", "obs:4"]
        conn.execute(
            "insert into staging.core_snapshot_members (snapshot_id, instrument_id, issuer_id, listing_id, observation_ids, member_sha256, factor_input) "
            "values (%s, %s, %s, %s, %s, %s, %s::jsonb) on conflict (snapshot_id, issuer_id) do nothing",
            (
                snapshot_id,
                f"instrument:{t_sym}",
                entity_id,
                f"listing:xnas:{t_sym}",
                member_obs,
                _sha(f"member:{entity_id}"),
                json.dumps({"operating_branch": "non_financial"}),
            ),
        )
    conn.execute(
        "insert into mart.metric_node_values (run_id, issuer_id, node_id, node_key, period, value, availability_status, reason_codes, source_evidence_status, confidence, tree_id, tree_version, tree_sha256, input_observation_ids, recorded_at) "
        "values (%s, %s, '6143cf17-ceba-5f78-a2d3-a7cc423c49a7'::uuid, 'gppe_uniform_charge_v0', '2025-12-31', 12.5, 'available', '{}', 'verified', 0.85, 'ef13b940-b695-5f5f-846a-a36face5cc3e'::uuid, 'production-topt-v0.2.0', %s, %s, %s::timestamptz) "
        "on conflict (run_id, issuer_id, node_id, period) do nothing",
        (
            capture_run_id,
            first_selected_entity_id,
            _hex(),
            obs_ids,
            executed_at,
        ),
    )
    conn.execute(
        "insert into mart.strategy_run_capture_bindings (capture_run_id, strategy_run_id, bound_by) values (%s, %s, 'tick')",
        (capture_run_id, preview_run_id),
    )
    _ensure_e2e_governed_head(conn, capture_run_id)
    return capture_run_id


def _seed_s3_documents(conn: psycopg.Connection) -> None:
    if not (os.environ.get("S3_ENDPOINT") or "").strip():
        return
    from llm_service.config import settings
    from truealpha_runtime.storage import put_object_bytes

    s3 = settings.to_s3_settings()
    s3.ensure_bucket()
    client = s3.client()
    prefix = settings.s3_documents_prefix.strip("/") or "documents"
    content_type = "text/markdown; charset=utf-8"

    for pid, _email, kind in E2E_PRINCIPALS:
        note_bytes = (
            f"# TrueAlpha E2E Research Note ({kind})\n\nSeeded owner-scoped library document for {pid}.\n"
        ).encode()
        digest = hashlib.sha256(note_bytes).hexdigest()
        object_key = f"{prefix}/{pid}/{digest[:2]}/{digest}"
        put_object_bytes(client, bucket=settings.s3_bucket, key=object_key, data=note_bytes, content_type=content_type)
        doc_id = f"document:{uuid.uuid5(uuid.NAMESPACE_URL, f'e2e-doc:{pid}')}"
        rev_id = f"revision:{uuid.uuid5(uuid.NAMESPACE_URL, f'e2e-rev:{pid}')}"
        conn.execute(
            "insert into app.research_documents (document_id, tenant_id, owner_principal_id) "
            "values (%s, %s, %s) on conflict (document_id) do nothing",
            (doc_id, E2E_TENANT_ID, pid),
        )
        conn.execute(
            "insert into app.research_document_revisions "
            "(revision_id, document_id, tenant_id, owner_principal_id, source_artifact_id, "
            "artifact_sha256, artifact_byte_length, artifact_content_type, object_key) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict (revision_id) do nothing",
            (
                rev_id,
                doc_id,
                E2E_TENANT_ID,
                pid,
                "report:e2e:theme:large_model_value",
                digest,
                len(note_bytes),
                content_type,
                object_key,
            ),
        )


def _seed_rich_e2e_surfaces(
    conn: psycopg.Connection,
    *,
    module_run_id: str,
    definition_sha256: str,
    strategy_version: str,
) -> None:
    # 1. mart.backtest_runs + valuations + trades
    bt_run_id = f"backtest-run:{_sha('e2e-backtest:v1')}"
    bt_metrics_payload = json.dumps(
        {
            "limitations": ["Fixture backtest over 2026-Q1 preview corpus."],
            "benchmark": {"never_filled": []},
            "sharpe_risk_free": {"series_id": "DGS3MO", "value": "0.0425"},
            "total_dividends_received": "1245.50",
            "statistical_validation": {
                "observations": 63,
                "t_stat": "1.8500",
                "p_value": "0.0680",
                "walk_forward": {
                    "is_sessions": 42,
                    "oos_sessions": 21,
                    "is_cagr": "0.1520",
                    "oos_cagr": "0.1310",
                    "is_sharpe": "1.3200",
                    "oos_sharpe": "1.1400",
                    "is_max_drawdown": "-0.0780",
                    "oos_max_drawdown": "-0.0850",
                    "oos_sharpe_retention": "0.8636",
                },
                "bootstrap_95_ci": {
                    "n_resamples": 500,
                    "sharpe_ci_low": "0.4500",
                    "sharpe_ci_high": "2.0500",
                    "cagr_ci_low": "0.0320",
                    "cagr_ci_high": "0.2640",
                },
                "deflated_sharpe": {
                    "probabilistic_sharpe": "0.9410",
                    "deflated_sharpe": "0.8120",
                    "expected_max_null_sharpe": "0.5200",
                    "trial_count": 4,
                },
            },
        }
    )
    conn.execute(
        "insert into mart.backtest_runs (run_id, strategy_key, strategy_version, universe_id, start_date, end_date, status, "
        "cagr_monthly, sharpe_daily, max_dd_daily, vol_daily, turnover_monthly, calmar_daily, metrics_payload, executed_at, "
        "definition_content_sha256, price_basis, claim_ceiling, benchmark_rule, benchmark_cagr, benchmark_max_dd) "
        "values (%s, 'large_model_value_v0', %s, 'universe:topt-us-2026-03-31', '2026-01-01', '2026-03-31', 'succeeded', "
        "0.1450, 1.2500, -0.0820, 0.1150, 0.2200, 1.7683, %s::jsonb, '2026-04-01T00:00:00Z', "
        "%s, 'adjusted_close', 'preview', 'equal_weight_universe', 0.0950, -0.1050) "
        "on conflict (run_id) do update set metrics_payload = excluded.metrics_payload",
        (bt_run_id, strategy_version, bt_metrics_payload, definition_sha256),
    )
    for res, vdate, nav, dd, bnav in (
        ("1M", "2026-01-31", "1.0200", "-0.0100", "1.0100"),
        ("1M", "2026-02-28", "1.0500", "-0.0300", "1.0250"),
        ("1M", "2026-03-31", "1.0950", "0.0000", "1.0450"),
        ("1D", "2026-01-02", "1.0000", "0.0000", "1.0000"),
        ("1D", "2026-02-13", "1.0320", "-0.0420", "1.0180"),
        ("1D", "2026-03-31", "1.0950", "0.0000", "1.0450"),
    ):
        conn.execute(
            "insert into mart.backtest_valuations (run_id, resolution, valuation_date, cum_nav, drawdown, gross_exposure, cash_weight, benchmark_cum_nav) "
            "values (%s, %s, %s, %s, %s, 0.9500, 0.0500, %s) on conflict (run_id, resolution, valuation_date) do nothing",
            (bt_run_id, res, vdate, nav, dd, bnav),
        )
    if not conn.execute("select 1 from mart.backtest_trades where run_id = %s limit 1", (bt_run_id,)).fetchone():
        conn.execute(
            "insert into mart.backtest_trades (run_id, trade_date, symbol, side, shares, execution_price, trade_value, weight_before, weight_after, fee_paid) "
            "values (%s, '2026-01-02', 'ADM', 'BUY', 100, 55.00, 5500.00, 0.0000, 0.2500, 1.50), "
            "(%s, '2026-01-02', 'DDOG', 'BUY', 50, 120.00, 6000.00, 0.0000, 0.2500, 1.50)",
            (bt_run_id, bt_run_id),
        )

    # 2. fund_holdings + QQQ governed head
    qqq_run_id = f"capture-run:{_sha('e2e-qqq-capture:v1')}"
    _ensure_e2e_governed_head(conn, qqq_run_id, universe_id="universe:qqq-us-2026-03-31", universe_version="2026-03-31")
    fund_uuid = "22222222-2222-5222-8222-222222222201"
    conn.execute(
        "insert into staging.entities (entity_id, kind, mint_rule, minted_by, birth_scheme, birth_value) "
        "values (%s, 'fund', 'uuidv5:v1', 'e2e-seed', 'legacy-id', 'etf:qqq') on conflict (entity_id) do nothing",
        (fund_uuid,),
    )
    conn.execute(
        "insert into staging.entity_aliases (entity_id, scheme, value, valid_from, transaction_time, source, raw_ref, method, confidence, mapping_version) "
        "values (%s, 'name', 'Invesco QQQ Trust', '2026-01-01', '2026-01-01T00:00:00Z', 'e2e-seed', 'e2e-seed', 'asserted', 1, 'e2e-seed:v1'), "
        "(%s, 'legacy-id', 'etf:qqq', '2026-01-01', '2026-01-01T00:00:00Z', 'e2e-seed', 'e2e-seed', 'asserted', 1, 'e2e-seed:v1'), "
        "(%s, 'ticker', 'QQQ', '2026-01-01', '2026-01-01T00:00:00Z', 'e2e-seed', 'e2e-seed', 'asserted', 1, 'e2e-seed:v1') on conflict do nothing",
        (fund_uuid, fund_uuid, fund_uuid),
    )
    if not conn.execute(
        "select 1 from staging.fund_holding_facts where fund_id = %s::uuid limit 1", (fund_uuid,)
    ).fetchone():
        adm_uuid = PREVIEW_ISSUERS["issuer:adm"][0]
        ddog_uuid = PREVIEW_ISSUERS["issuer:ddog"][0]
        conn.execute(
            "insert into staging.fund_holding_facts (fund_id, holding_id, holding_name, report_period, transaction_time, recorded_at, cusip, isin, balance, value_usd, percent_of_net_assets, confidence, raw_ref) "
            "values (%s::uuid, %s::uuid, 'Archer-Daniels-Midland', '2026-03-31', '2026-03-31T23:59:59Z', '2026-03-31T23:59:59Z', '039483102', 'US0394831020', 1000, 1250000, 12.50, 0.92, 'e2e-seed:nport:1'), "
            "(%s::uuid, %s::uuid, 'Datadog Inc.', '2026-03-31', '2026-03-31T23:59:59Z', '2026-03-31T23:59:59Z', '23804L103', 'US23804L1035', 500, 850000, 8.50, 0.92, 'e2e-seed:nport:1')",
            (fund_uuid, adm_uuid, fund_uuid, ddog_uuid),
        )
    conn.execute(
        "insert into mart.fund_virtual_company (run_id, fund_id, fund_name, report_period, transaction_time, cutoff, "
        "definition_version, definition_sha256, weighted_valuation_gap, total_weight_pct, resolved_weight_pct, valued_weight_pct, "
        "lines, valued_lines, confidence, reason_codes, availability_status, source_evidence_status, valuation_basis) "
        "values (%s, %s, 'Invesco QQQ Trust', '2026-03-31', '2026-03-31T23:59:59Z', %s, '1.0.0', %s, 0.12, 21.00, 21.00, 21.00, "
        "2, 2, 0.90, %s, 'available', 'verified', 'price_to_gross_profit') on conflict (run_id, fund_id) do nothing",
        (qqq_run_id, fund_uuid, PREVIEW_CUTOFF, _sha("e2e-fund-def:v1"), ["e2e_seed"]),
    )

    # 3. mart.issuer_theme_purity
    partition_id = f"segment-partition:{_sha('e2e-theme-partition:v1')}"
    theme_def_sha = _sha("e2e-theme-def:v1")
    for key, cik in (("issuer:ddog", 1561550), ("issuer:shop", 1594805)):
        conn.execute(
            "insert into mart.issuer_theme_purity (run_id, issuer_id, cik, theme_id, theme, definition_version, definition_sha256, "
            "cutoff, period_end, partition_id, theme_share, consolidated_revenue, in_theme_revenue, out_of_theme_revenue, "
            "unclassified_revenue, partition_residual, segments, confidence, reason_codes, extractor, availability_status, "
            "source_evidence_status) "
            "values (%s, %s, %s, 'ai-infrastructure', 'AI Infrastructure', '1.0.0', %s, %s, '2025-12-31', %s, 0.7500, "
            "100000000, 75000000, 25000000, 0, 0, 2, 0.88, %s, 'model:glm:v1', 'available', 'verified') "
            "on conflict (run_id, issuer_id, theme_id) do nothing",
            (
                module_run_id,
                PREVIEW_ISSUERS[key][0],
                cik,
                theme_def_sha,
                PREVIEW_CUTOFF,
                partition_id,
                ["verified_segments"],
            ),
        )

    # 4. mart.research_card_artifacts (validated via verify_card_html)
    adm_uuid = PREVIEW_ISSUERS["issuer:adm"][0]
    card_cutoff = datetime(2026, 3, 31, 23, 59, 59, tzinfo=UTC)
    card = ResearchCard(
        card_kind=CardKind.COMPANY,
        title="ADM · Archer-Daniels-Midland",
        cutoff_at=card_cutoff,
        generated_from_report_id="report:e2e:adm",
        research_risk_note="Research hypothesis only.",
        source_attribution="TrueAlpha E2E",
        subjects=(
            CardSubject(
                subject_id=adm_uuid,
                display_name="ADM · Archer-Daniels-Midland",
                ticker="ADM",
                availability=AvailabilityStatus.AVAILABLE,
                claim_class=ClaimClass.RESEARCH_HYPOTHESIS,
                metrics=(),
            ),
        ),
    )
    card_html = (
        f"<!DOCTYPE html><html><body style='width:{XHS_CARD_WIDTH_PX}px;height:{XHS_CARD_HEIGHT_PX}px'>"
        "<h1>ADM · Archer-Daniels-Midland</h1>"
        "<p>As of 2026-03-31: GPPE research summary for E2E verification.</p>"
        "</body></html>"
    )
    ok, violations = verify_card_html(card, card_html)
    if not ok:
        raise RuntimeError(f"seed card failed verify_card_html: {violations}")
    conn.execute(
        "insert into mart.research_card_artifacts (run_id, card_id, card_kind, subject_key, convention, universe, "
        "cutoff_at, card_json, html, render_mode, model, model_invocation_ref, prompt_sha256) "
        "values (%s, %s, %s, %s, 'historical_cagr', 'topt', %s, %s::jsonb, %s, 'model_glm', 'glm-4.5', null, %s) "
        "on conflict (run_id, card_kind, subject_key, convention, universe) do nothing",
        (
            module_run_id,
            card.card_id,
            card.card_kind.value,
            adm_uuid,
            card_cutoff,
            render_card_json(card),
            card_html,
            _sha("e2e-card-prompt:v1"),
        ),
    )

    # 5. ops.nightly_verdicts
    if not conn.execute("select 1 from ops.nightly_verdicts where dagster_run_id = 'e2e-seed-1' limit 1").fetchone():
        for check_name in (
            "output_invariants",
            "model_key_health",
            "research_cards",
            "nightly_backtest",
            "question_coverage@topt",
        ):
            conn.execute(
                "insert into ops.nightly_verdicts (check_name, ran_at, ok, summary, dagster_run_id) "
                "values (%s, now(), true, 'e2e seeded', 'e2e-seed-1')",
                (check_name,),
            )

    # 6. DataHub stats (ingestion_health_log, output_invariant_results, api_call_ledger, question_coverage, confidence)
    if not conn.execute("select 1 from staging.ingestion_health_log where note = 'e2e seed' limit 1").fetchone():
        conn.execute(
            "insert into staging.ingestion_health_log (source, metric, value, note) values ('sec', 'e2e_backfill_lag', 0, 'e2e seed')"
        )
    if not conn.execute(
        "select 1 from ops.output_invariant_results where dagster_run_id = 'e2e-seed-1' limit 1"
    ).fetchone():
        conn.execute(
            "insert into ops.output_invariant_results (dagster_run_id, checked_at, invariant_id, kind, population, violation_count, deferred, sample_rows) "
            "values ('e2e-seed-1', now(), 'selected-weights-close', 'hard', 5, 0, false, '[]'::jsonb)"
        )
    if not conn.execute("select 1 from staging.api_call_ledger where run_key = 'e2e-seed-1' limit 1").fetchone():
        conn.execute(
            "insert into staging.api_call_ledger (source, endpoint, caller, ok, status_code, duration_ms, run_key) "
            "values ('sec', '/api/xbrl', 'e2e-seed', true, 200, 85, 'e2e-seed-1')"
        )
    qc_sha = _sha("e2e-qc:v1")
    conn.execute(
        "insert into mart.question_coverage_report (report_id, content_sha256, universe_id, run_id, cutoff, requirements_sha256, payload) "
        "values (%s, %s, 'universe:topt-us-2026-03-31', %s, %s, %s, %s::jsonb) on conflict (report_id) do nothing",
        (
            f"question-coverage-report:{qc_sha}",
            qc_sha,
            module_run_id,
            PREVIEW_CUTOFF,
            _sha("e2e-qc-req:v1"),
            json.dumps(
                {
                    "questions": {
                        "q1": {
                            "answered": 5,
                            "denominator": 5,
                            "not_applicable": 0,
                            "by_class": {},
                            "violations": {},
                        }
                    }
                }
            ),
        ),
    )
    conf_sha = _sha("e2e-conf:v1")
    conn.execute(
        "insert into mart.datahub_confidence_report (report_id, content_sha256, universe_id, run_id, cutoff, payload) "
        "values (%s, %s, 'universe:topt-us-2026-03-31', %s, %s, %s::jsonb) on conflict (report_id) do nothing",
        (
            f"datahub-confidence-report:{conf_sha}",
            conf_sha,
            module_run_id,
            PREVIEW_CUTOFF,
            json.dumps(
                {
                    "families": {
                        "close": {
                            "cells": 5,
                            "mean_confidence": "0.9000",
                            "by_independent_origins": {"1": 5},
                            "agreement_rate": "1.0000",
                        }
                    },
                    "tier_counts": {"close": {"high": 5, "medium": 0, "low": 0}},
                }
            ),
        ),
    )


def main() -> int:
    principals_only = "--principals-only" in sys.argv
    db_url = os.environ.get("DATABASE_URL")
    password = os.environ.get("E2E_PASSWORD", "")
    if not db_url or len(password) < 12:
        print("DATABASE_URL and E2E_PASSWORD (>=12 chars) are required", file=sys.stderr)
        return 1
    pw_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=10)).decode("ascii")
    canon = json.loads(CANON_PATH.read_text(encoding="utf-8"))["report"]
    preview = json.loads(PREVIEW_PATH.read_text(encoding="utf-8"))
    corpus_sha = preview["corpus_sha256"]
    preview_run_id = f"strategy-run:{_sha(f'e2e-preview-run:{corpus_sha}:{PREVIEW_CUTOFF}')}"

    with Postgres(url=db_url).connect() as conn:
        conn.execute("insert into app.tenants (tenant_id) values (%s) on conflict do nothing", (E2E_TENANT_ID,))
        for pid, email, kind in E2E_PRINCIPALS:
            conn.execute(
                "insert into app.principals (principal_id, tenant_id, principal_kind) values (%s, %s, %s) on conflict (principal_id) do nothing",
                (pid, E2E_TENANT_ID, kind),
            )
            conn.execute(
                "insert into app.principal_credentials (principal_id, email, hashed_password) values (%s, %s, %s) "
                "on conflict (principal_id) do update set email = excluded.email, hashed_password = excluded.hashed_password",
                (pid, email, pw_hash),
            )
        if principals_only:
            conn.commit()
            return 0

        for run_dict, decisions in (
            (canon["run"], canon["decisions"]),
            (
                {
                    "strategy_run_id": preview_run_id,
                    "content_sha256": _sha(f"e2e-preview-content:{preview['corpus_sha256']}"),
                    "strategy_key": preview["strategy_id"],
                    "strategy_version": canon["run"]["strategy_version"],
                    "definition_content_sha256": canon["run"]["definition_content_sha256"],
                    "corpus_sha256": preview["corpus_sha256"],
                    "claim_ceiling": "preview",
                    "executed_at": "2027-06-02T00:00:00Z",
                },
                [
                    d
                    | {
                        "issuer_id": PREVIEW_ISSUERS[d["issuer_id"]][0],
                        "content_sha256": _sha(
                            json.dumps(d | {"entity_id": PREVIEW_ISSUERS[d["issuer_id"]][0]}, sort_keys=True)
                        ),
                        "strategy_decision_id": f"strategy-decision:{_sha(json.dumps(d | {'entity_id': PREVIEW_ISSUERS[d['issuer_id']][0]}, sort_keys=True))}",
                    }
                    for d in preview["decisions"]
                    if d["cutoff_at"] == PREVIEW_CUTOFF and d["issuer_id"] in PREVIEW_ISSUERS
                ],
            ),
        ):
            conn.execute(
                "insert into mart.strategy_runs (strategy_run_id, content_sha256, strategy_key, strategy_version, "
                "definition_content_sha256, corpus_sha256, claim_ceiling, executed_at) "
                "values (%s, %s, %s, %s, %s, %s, %s, %s) on conflict (strategy_run_id) do nothing",
                (
                    run_dict["strategy_run_id"],
                    run_dict["content_sha256"],
                    run_dict["strategy_key"],
                    run_dict["strategy_version"],
                    run_dict["definition_content_sha256"],
                    run_dict["corpus_sha256"],
                    run_dict["claim_ceiling"],
                    run_dict["executed_at"],
                ),
            )
            for d in decisions:
                conn.execute(
                    "insert into mart.strategy_decisions (strategy_decision_id, content_sha256, strategy_run_id, issuer_id, "
                    "cutoff_at, capital_adjusted_labor_efficiency, tier, current_price_to_sales, target_price_to_sales, "
                    "valuation_gap, eligible, outcome, exclusion_reason, rank, target_weight, "
                    "current_price_to_gross_profit, target_price_to_gross_profit) "
                    "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "on conflict (strategy_decision_id) do nothing",
                    (
                        d["strategy_decision_id"],
                        d["content_sha256"],
                        run_dict["strategy_run_id"],
                        d["issuer_id"],
                        d["cutoff_at"],
                        d.get("capital_adjusted_labor_efficiency"),
                        d.get("tier"),
                        d.get("current_price_to_sales"),
                        d.get("target_price_to_sales"),
                        d.get("valuation_gap"),
                        d["eligible"],
                        d["outcome"],
                        d.get("exclusion_reason"),
                        d.get("rank"),
                        d.get("target_weight"),
                        d.get("current_price_to_gross_profit"),
                        d.get("target_price_to_gross_profit"),
                    ),
                )

        conn.execute("set local session_replication_role = replica")
        selected_rows = sorted(
            (
                d
                for d in preview["decisions"]
                if d["cutoff_at"] == PREVIEW_CUTOFF and d["issuer_id"] in PREVIEW_ISSUERS and d["outcome"] == "selected"
            ),
            key=lambda d: (d.get("rank") or 999, PREVIEW_ISSUERS[d["issuer_id"]][0]),
        )
        module_run_id = (
            _seed_trace_lineage(
                conn, preview_run_id, "2027-06-02T00:00:00Z", PREVIEW_ISSUERS[selected_rows[0]["issuer_id"]][0]
            )
            if selected_rows
            else preview_run_id
        )
        for entity_id, legacy_id, mic_ticker, _ticker, display_name in PREVIEW_ISSUERS.values():
            conn.execute(
                "insert into staging.entities (entity_id, kind, mint_rule, minted_by, birth_scheme, birth_value) "
                "values (%s, 'issuer', 'uuidv5:v1', 'e2e-seed', 'lei', %s) on conflict (entity_id) do nothing",
                (entity_id, legacy_id),
            )
            conn.execute(
                "insert into staging.entity_aliases (entity_id, scheme, value, valid_from, transaction_time, source, raw_ref, method, confidence, mapping_version) "
                "values (%s, 'legacy-id', %s, '2026-01-01', '2026-01-01T00:00:00Z', 'e2e-seed', 'e2e-seed', 'asserted', 1, 'e2e-seed:v1'), "
                "(%s, 'mic-ticker', %s, '2026-01-01', '2026-01-01T00:00:00Z', 'e2e-seed', 'e2e-seed', 'asserted', 1, 'e2e-seed:v1'), "
                "(%s, 'name', %s, '2026-01-01', '2026-01-01T00:00:00Z', 'e2e-seed', 'e2e-seed', 'asserted', 1, 'e2e-seed:v1') on conflict do nothing",
                (entity_id, legacy_id, entity_id, mic_ticker, entity_id, display_name),
            )
            conn.execute(
                "insert into mart.issuer_analyst_ratings (run_id, issuer_id, cutoff, consensus_rating, analysts_count, buy_count, hold_count, sell_count, confidence, reason_codes, extractor, availability_status, source_evidence_status) "
                "values (%s, %s, %s, 4.35, 18, 12, 5, 1, 0.88, %s, 'origin:moomoo:v1', 'available', 'verified') on conflict (run_id, issuer_id) do nothing",
                (module_run_id, entity_id, PREVIEW_CUTOFF, ["target_price:195.00", "consensus:buy"]),
            )
            conn.execute(
                "insert into mart.issuer_supply_chain_exposure (run_id, issuer_id, cutoff, exposure_score, direct_partners, suppliers_count, customers_count, max_partner_share, confidence, reason_codes, extractor, availability_status, source_evidence_status) "
                "values (%s, %s, %s, 0.72, 6, 3, 3, 0.34, 0.85, %s, 'graph:kg-edges:v1', 'available', 'verified') on conflict (run_id, issuer_id) do nothing",
                (module_run_id, entity_id, PREVIEW_CUTOFF, ["supplier:tsmc", "customer:msft"]),
            )
            conn.execute(
                "insert into staging.entity_aliases (entity_id, scheme, value, valid_from, transaction_time, source, raw_ref, method, confidence, mapping_version) "
                "values (%s, 'ticker', %s, '2026-01-01', '2026-01-01T00:00:00Z', 'e2e-seed', 'e2e-seed', 'asserted', 1, 'e2e-seed:v1') on conflict do nothing",
                (entity_id, mic_ticker.split(":", 1)[1]),
            )

        _seed_rich_e2e_surfaces(
            conn,
            module_run_id=module_run_id,
            definition_sha256=canon["run"]["definition_content_sha256"],
            strategy_version=canon["run"]["strategy_version"],
        )
        _seed_s3_documents(conn)
        conn.commit()
        from truealpha_runtime.mart_refresh import refresh_mart_materialized_views

        refresh_mart_materialized_views(conn, concurrently=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
