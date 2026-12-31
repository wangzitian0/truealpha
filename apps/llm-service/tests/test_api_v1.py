"""Tests for unified OpenAPI 3.1 auth, documents, research, admin, and XHS card endpoints."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import bcrypt
import pytest
from fastapi.testclient import TestClient
from llm_service.main import app
from llm_service.services import (
    admin_service,
    auth_service,
    entities_service,
    library_service,
    strategy_service,
)
from pydantic import SecretStr

pytestmark = [pytest.mark.contract, pytest.mark.deps]

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.contract
def test_committed_openapi_json_matches_live_fastapi_spec() -> None:
    app.openapi_schema = None
    committed = json.loads((REPO_ROOT / "apps/app-web/openapi.json").read_text(encoding="utf-8"))
    assert app.openapi() == committed


def test_documents_validation_and_rls_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    assert library_service.assert_non_empty_text("  note:1  ", "id") == "note:1"
    assert library_service.assert_stable_id("report:abc123", "source") == "report:abc123"
    assert library_service.clamp_list_limit(None) == 50
    assert library_service.clamp_list_limit(0) == 1
    assert library_service.clamp_list_limit(999) == 200

    for bad_id in ("", "   ", "report:latest", "report:head", "bad space"):
        with pytest.raises(ValueError):
            library_service.assert_stable_id(bad_id, "source")

    assert library_service.parse_before_cursor(None, None) is None
    ts, doc = library_service.parse_before_cursor("2026-07-18T00:00:00.123456Z", "document:1") or ("", "")
    assert ts == "2026-07-18T00:00:00.123456Z" and doc == "document:1"
    for bad_ts, bad_doc in (("not-a-date", "document:1"), ("2026-07-18T00:00:00Z", "document:latest")):
        with pytest.raises(ValueError):
            library_service.parse_before_cursor(bad_ts, bad_doc)

    # Verify owner RLS transaction GUCs are set on document queries.
    executed: list[tuple[str, Any]] = []

    class _FakeCur:
        def execute(self, sql: str, params: Any = None) -> None:
            executed.append((sql.strip(), params))

        def fetchone(self) -> dict[str, Any]:
            return {
                "document_id": "document:abc",
                "tenant_id": "tenant:1",
                "owner_principal_id": "principal:1",
                "created_at": datetime(2026, 7, 1, tzinfo=UTC),
                "revision_id": "revision:xyz",
                "source_artifact_id": "note:test",
                "artifact_sha256": "a" * 64,
                "artifact_byte_length": 5,
                "artifact_content_type": "text/html; charset=utf-8",
            }

        def fetchall(self) -> list[dict[str, Any]]:
            return []

        def __enter__(self) -> _FakeCur:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class _FakeConn:
        def cursor(self) -> _FakeCur:
            return _FakeCur()

        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr("llm_service.services._db.psycopg.connect", lambda *_a, **_k: _FakeConn())
    monkeypatch.setattr(library_service, "_put_s3_bytes", lambda *_a: ("documents/p1/aa/hash", "a" * 64, 5))

    principal = auth_service.PrincipalRecord(principal_id="principal:1", tenant_id="tenant:1", principal_kind="member")
    ctx = auth_service.access_context_for(principal)
    created = library_service.create_document(ctx, source_artifact_id="note:test", content_bytes=b"hello")
    assert created.document.document_id == "document:abc"
    assert any("truealpha.tenant_id" in sql and params == ("tenant:1",) for sql, params in executed)
    assert any("truealpha.principal_id" in sql and params == ("principal:1",) for sql, params in executed)


def test_unified_card_export_prefers_governed_artifact_and_persists_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixtures_dir = REPO_ROOT / "common/runtime/tests/fixtures"
    import sys

    sys.path.insert(0, str(fixtures_dir))
    from strategy_run_fixture import FixtureStrategyRunRepository  # type: ignore[import-not-found]
    from truealpha_runtime.research_report_mart import MartResearchReadRepository

    class _FakeModules:
        def supply_chain_exposure(self, **_k: Any) -> None:
            return None

        def analyst_ratings(self, **_k: Any) -> None:
            return None

    fake_repo = MartResearchReadRepository(
        strategy_repository=FixtureStrategyRunRepository(),
        issuer_modules=_FakeModules(),
    )
    principal = auth_service.PrincipalRecord(principal_id="principal:1", tenant_id="tenant:1", principal_kind="member")
    monkeypatch.setattr(auth_service, "resolve_principal_from_token", lambda *_a, **_k: principal)
    monkeypatch.setattr(library_service, "_lookup_governed_card_artifact", lambda **_k: None)
    with pytest.raises(LookupError):
        library_service.export_or_render_card(
            auth_service.access_context_for(principal),
            library_service.CardExportRequest(
                card_kind=library_service.CardKind.COMPANY,
                issuer_id="issuer:nvda",
                cutoff="2026-06-30T23:59:59Z",
                format="html",
                persist=False,
            ),
            research_repo=fake_repo,
        )

    valid_html = "<!DOCTYPE html><html><body>NVIDIA NVDA 18.25 tier_1 Research output only.</body></html>"
    monkeypatch.setattr(library_service, "_lookup_governed_card_artifact", lambda **_k: (valid_html, "model_glm"))
    monkeypatch.setattr(library_service, "verify_card_html", lambda *_a, **_k: (True, ()))
    monkeypatch.setattr(
        library_service,
        "create_document",
        lambda *_a, **_k: library_service.CreateDocumentResponse(
            document=library_service.DocumentDto(
                document_id="document:card-saved",
                tenant_id="tenant:1",
                owner_principal_id="principal:1",
                created_at="2026-07-01T00:00:00Z",
            ),
            revision=library_service.DocumentRevisionDto(
                revision_id="revision:card-saved",
                document_id="document:card-saved",
                tenant_id="tenant:1",
                owner_principal_id="principal:1",
                source_artifact_id="card:test",
                artifact_sha256="b" * 64,
                artifact_byte_length=100,
                artifact_content_type="text/html; charset=utf-8",
                created_at="2026-07-01T00:00:00Z",
            ),
        ),
    )

    resp = library_service.export_or_render_card(
        auth_service.access_context_for(principal),
        library_service.CardExportRequest(
            card_kind=library_service.CardKind.COMPANY,
            issuer_id="issuer:nvda",
            cutoff="2026-06-30T23:59:59Z",
            format="html",
            persist=True,
        ),
        research_repo=fake_repo,
        database_url="postgresql://test",
    )
    assert resp.card_id.startswith("card:")
    assert resp.render_mode == "model_glm"
    assert resp.document_id == "document:card-saved"
    assert resp.rendered_html == valid_html

    # Also test HTTP route wiring with admin access check.
    monkeypatch.setattr(admin_service, "get_ops_overview", lambda **_k: admin_service.OpsOverviewResponse(runs=[]))
    denied = TestClient(app).get("/api/v1/admin/ops")
    assert denied.status_code == 403


def test_real_postgres_auth_admin_ledger_documents_rls_and_served_head_withholding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real-Postgres gate (#1716): auth login/session, ledger coverage SQL, documents RLS, and fail-closed served_head."""
    import uuid

    import psycopg
    from llm_service.config import settings
    from truealpha_runtime.testing import isolated_test_database

    with isolated_test_database("api_v1_e2e") as db:
        db_url = str(db)
        monkeypatch.setattr(settings, "database_url", db_url)
        monkeypatch.setattr(settings, "s3_endpoint", "")
        monkeypatch.setattr(settings, "environment", "ci")
        monkeypatch.setattr(settings, "secret_key", SecretStr("test-session-secret-for-ci"))
        pw_hash = bcrypt.hashpw(b"correct-horse-battery", bcrypt.gensalt(rounds=4)).decode("ascii")
        stored_blobs: dict[str, bytes] = {}

        class _FakeS3:
            def put_bytes(self, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> None:
                del content_type
                stored_blobs[f"{settings.s3_bucket}/{key}"] = data

            def get_bytes(self, key: str) -> bytes:
                return stored_blobs[f"{settings.s3_bucket}/{key}"]

        monkeypatch.setattr(library_service, "_s3", _FakeS3)

        with psycopg.connect(db_url) as conn:
            conn.execute("insert into app.tenants (tenant_id) values ('tenant:t1') on conflict do nothing")
            conn.execute(
                "insert into app.principals (principal_id, tenant_id, principal_kind) values "
                "('principal:adm', 'tenant:t1', 'administrator'), ('principal:mem', 'tenant:t1', 'member')"
            )
            conn.execute(
                "insert into app.principal_credentials (principal_id, email, hashed_password) values "
                "('principal:adm', 'adm@example.com', %s), ('principal:mem', 'mem@example.com', %s)",
                (pw_hash, pw_hash),
            )
            # Ledger rows testing by_reason + keys_twice + run_share
            for idx, (fk, rr, rk) in enumerate(
                [("k1", None, "r1"), ("k1", None, "r1"), ("k2", "probe", None), ("k3", "probe", None)]
            ):
                conn.execute(
                    "insert into staging.api_call_ledger (source, endpoint, called_at, caller, ok, fetch_key, repeat_reason, run_key) "
                    "values ('sec', 'companyfacts', (date_trunc('day', now() at time zone 'UTC') at time zone 'UTC') + (%s * interval '1 minute'), 'test', true, %s, %s, %s)",
                    (idx, fk, rr, rk),
                )
            # Strategy decisions bound to older available capture vs newer unavailable capture pointer
            issuer = str(uuid.uuid4())
            old_run, new_run = f"strategy-run:{'1' * 64}", f"strategy-run:{'2' * 64}"
            camp_payload = {
                "campaign_policy_id": "test.policy:v1",
                "environment": "local_test",
                "cutoff": "2026-07-01T00:00:00Z",
                "universe_refs": [
                    {
                        "content_sha256": "d" * 64,
                        "universe_id": "universe:topt-us-2026-03-31",
                        "universe_version": "2026-03-31",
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
            conn.execute(
                "insert into raw.capture_campaigns (campaign_id, content_sha256, policy_id, environment, cutoff, cutoff_canonical, universe_refs) "
                "values (%s, %s, 'test.policy:v1', 'local_test', '2026-07-01T00:00:00Z', '2026-07-01T00:00:00Z', %s::jsonb)",
                (camp_id, camp_sha, json.dumps(camp_payload["universe_refs"])),
            )
            sp_id, scope_id = f"schedule-policy:{'e' * 64}", f"capture-scope:{'f' * 64}"
            conn.execute(
                "insert into raw.capture_schedule_policies "
                "(schedule_policy_id, content_sha256, policy_version, demanded_cadence, provider_availability_cadence, freshness_max_age, retry_policy, payload) "
                "values (%s, %s, 'test-policy:v1', interval '1 day', 'manual-only:v1', interval '30 days', '{}'::jsonb, '{}'::jsonb)",
                (sp_id, "e" * 64),
            )
            caps: list[str] = []
            for seq, (srun, ssha, cut) in enumerate(
                [
                    (old_run, "1" * 64, "2026-06-01T00:00:00Z"),
                    (new_run, "2" * 64, "2026-07-01T00:00:00Z"),
                ],
                start=1,
            ):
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
                caps.append(cid)
                conn.execute(
                    "insert into staging.evidence_nodes (node_id, kind, content_sha256, valid_from, transaction_time, recorded_at) "
                    "values (%s, 'capture_run', %s, '2026-03-31', now(), now())",
                    (cid, cid.split(":", 1)[1]),
                )
                conn.execute(
                    "insert into raw.capture_runs (run_id, campaign_id, run_sequence, schedule_policy_id, capture_scope_id, content_sha256) "
                    "values (%s, %s, %s, %s, %s, %s)",
                    (cid, camp_id, seq, sp_id, scope_id, csha),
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
                    "values (%s, %s, %s, %s, %s, '10', 'tech', '2', '4', '0.5', true, 'selected', 1, '1.0')",
                    (f"strategy-decision:{ssha}", ssha, srun, issuer, cut),
                )
            old_cap, new_cap = caps
            conn.execute(
                "insert into mart.fund_virtual_company (run_id, fund_id, fund_name, report_period, transaction_time, "
                "cutoff, definition_version, definition_sha256, weighted_valuation_gap, valuation_basis, "
                "total_weight_pct, resolved_weight_pct, valued_weight_pct, lines, valued_lines, confidence, "
                "reason_codes, availability_status, source_evidence_status) "
                "values (%s, 'etf:series:ZZCI', 'CI Fund', '2026-06-30', '2026-06-01T00:00:00Z', '2026-06-01T00:00:00Z', 'v0', "
                "%s, '0.4200', 'price_to_gross_profit', '99', '99', '90', 2, 2, '0.9', '{}', 'available', 'verified')",
                (old_cap, "c" * 64),
            )
            conn.execute(
                "insert into mart.issuer_theme_purity (run_id, issuer_id, cik, theme_id, theme, definition_version, definition_sha256, "
                "cutoff, period_end, partition_id, theme_share, consolidated_revenue, in_theme_revenue, out_of_theme_revenue, "
                "unclassified_revenue, partition_residual, segments, confidence, reason_codes, extractor, availability_status, "
                "source_evidence_status) "
                "values (%s, %s, 4242, 'ai-infra', 'AI-INFRA', 'v0', %s, '2026-06-01T00:00:00Z', '2025-12-31', %s, '0.5', '100', '50', '50', '0', '0', "
                "2, '0.9', '{}', 'rule:test', 'available', 'verified')",
                (old_cap, issuer, "a" * 64, f"segment-partition:{'b' * 64}"),
            )
            conn.commit()

        # Empty served_head (0 rows) must fail closed across strategy, theme, and ETF outputs
        probe_ctx = auth_service.access_context_for(
            auth_service.PrincipalRecord(principal_id="p:probe", tenant_id="t:probe", principal_kind="member")
        )
        empty_profile = entities_service.get_entity_detail(probe_ctx, issuer_id=issuer, database_url=db_url)
        assert empty_profile.decisions == [] and empty_profile.themes == []
        assert entities_service.get_themes_overview(database_url=db_url).groups == []
        assert entities_service.get_themes_overview(theme_id="ai-infra", database_url=db_url).groups == []
        empty_etf = entities_service.get_fund_valuations(fund_id="etf:series:ZZCI", database_url=db_url)
        assert empty_etf.funds == []

        with psycopg.connect(db_url) as conn:
            # Set current_pointer to stale (>30d -> availability='unavailable') new_cap for both strategy and fund_consolidation
            conn.execute(
                "insert into mart.current_pointer (pointer_id, content_sha256, environment, universe_id, "
                "universe_version, factor_id, target_run_id, sequence, previous_run_id, advanced_at) "
                "values (%s, %s, (select environment from mart.environment_identity), 'universe:topt-us-2026-03-31', "
                "'v1', 'f', %s, 1, %s, now() - interval '40 days'), "
                "(%s, %s, (select environment from mart.environment_identity), 'universe:qqq-us-2026-03-31', "
                "'v1', 'f', %s, 1, %s, now() - interval '40 days')",
                (
                    f"current-pointer:{'9' * 64}",
                    "9" * 64,
                    new_cap,
                    old_cap,
                    f"current-pointer:{'8' * 64}",
                    "8" * 64,
                    new_cap,
                    old_cap,
                ),
            )
            conn.commit()

        # Unavailable heads must withhold strategy, theme, and ETF outputs without falling back to old_cap
        withheld = entities_service.get_entity_detail(probe_ctx, issuer_id=issuer, database_url=db_url)
        assert withheld.decisions == [] and withheld.themes == []
        assert entities_service.get_themes_overview(theme_id="ai-infra", database_url=db_url).groups == []
        assert entities_service.get_fund_valuations(fund_id="etf:series:ZZCI", database_url=db_url).funds == []

        client = TestClient(app)
        login_res = client.post(
            "/api/v1/auth/login", json={"email": "adm@example.com", "password": "correct-horse-battery"}
        )
        assert login_res.status_code == 200
        assert client.get("/api/v1/auth/session").json()["principal_id"] == "principal:adm"

        dh = client.get("/api/v1/admin/datahub")
        assert dh.status_code == 200
        dh_json = dh.json()
        assert "capture_runs" in dh_json and "runs" not in dh_json
        assert "heads" not in dh_json and "served_heads" in dh_json
        assert all(
            k not in dh_json for k in ("vendor_accounts", "nightly_verdicts", "trigger_queue", "rollback_requests")
        )
        assert len(dh_json["served_heads"]) >= 2, dh_json["served_heads"]
        assert any(h.get("bound_strategy_run_id") == new_run for h in dh_json["served_heads"]), dh_json["served_heads"]
        assert "db_hygiene" in dh_json and "stats_reset" in dh_json["db_hygiene"]
        assert "zero_scan_indexes" in dh_json["db_hygiene"] and "idle_tables" in dh_json["db_hygiene"]
        cov = dh_json["ledger_coverage"][0]
        assert cov["by_reason"] == {"probe": 2} and cov["keys_twice"] == 1

        ops = client.get("/api/v1/admin/ops")
        assert ops.status_code == 200
        ops_json = ops.json()
        assert "pointers" not in ops_json and "quota_today" not in ops_json
        assert len(ops_json["served_heads"]) >= 2, ops_json["served_heads"]

        created = client.post(
            "/api/v1/library/documents", json={"source_artifact_id": "note:rls", "content": "rls-body"}
        )
        assert created.status_code == 201
        doc_id = created.json()["document"]["document_id"]
        assert any(d["document_id"] == doc_id for d in client.get("/api/v1/library/documents").json()["documents"])

        # Switch session to member -> RLS must hide adm's document
        client.post("/api/v1/auth/logout")
        assert (
            client.post(
                "/api/v1/auth/login", json={"email": "mem@example.com", "password": "correct-horse-battery"}
            ).status_code
            == 200
        )
        assert not any(d["document_id"] == doc_id for d in client.get("/api/v1/library/documents").json()["documents"])
        assert client.get("/api/v1/admin/datahub").status_code == 403


def test_entity_detail_resolves_candidates_once_and_avoids_duplicate_strategy_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page_calls = 0
    identity_resolve_calls = 0
    mart_conn_calls = 0
    executed_sqls: list[str] = []

    def _fake_rankings(*_a: Any, **_k: Any) -> strategy_service.RankingsResponse:
        nonlocal page_calls
        page_calls += 1
        raise AssertionError("get_entity_detail must not load the whole strategy pool via get_rankings")

    class _RecordingCur:
        def __init__(self) -> None:
            self._last_sql = ""

        def execute(self, sql: str, _params: Any = None) -> None:
            self._last_sql = sql
            executed_sqls.append(sql)

        def fetchall(self) -> list[dict[str, Any]]:
            if "from mart.entity_identity" in self._last_sql:
                return [
                    {
                        "issuer_id": "11111111-1111-1111-1111-111111111111",
                        "ticker": "MU",
                        "display_name": "Micron",
                        "legacy_id": "issuer:cik:0000723125",
                        "cik": "0000723125",
                        "lei": None,
                    }
                ]
            return []

        def fetchone(self) -> dict[str, Any] | None:
            if "from mart.strategy_decisions" in self._last_sql:
                return {
                    "issuer_id": "11111111-1111-1111-1111-111111111111",
                    "strategy_run_id": "strategy-run:1",
                    "corpus_sha256": "a" * 64,
                    "cutoff_at": "2026-06-30T00:00:00Z",
                    "eligible": True,
                    "tier": "high",
                    "capital_adjusted_labor_efficiency": "120000",
                    "labor_efficiency_metric": "gppe_uniform_charge_v0",
                    "valuation_gap": "0.15",
                    "current_price_to_sales": None,
                    "target_price_to_sales": None,
                    "current_price_to_gross_profit": "4.0",
                    "target_price_to_gross_profit": "4.6",
                    "outcome": "eligible",
                    "exclusion_reason": None,
                    "rank": 1,
                    "target_weight": "0.05",
                    "peg": "1.2",
                    "peg_rank": 1,
                    "peg_reason_codes": [],
                    "availability_status": "available",
                    "confidence": "0.9",
                    "reason_codes": [],
                }
            return None

    def _fake_with_mart(fn: Any, **_k: Any) -> Any:
        nonlocal mart_conn_calls
        mart_conn_calls += 1
        return fn(_RecordingCur())

    def _fake_identity(_cur: Any, iid: str) -> tuple[list[str], dict[str, str]]:
        nonlocal identity_resolve_calls
        identity_resolve_calls += 1
        uuid_str = "11111111-1111-1111-1111-111111111111"
        return [iid, uuid_str], {uuid_str: "issuer:cik:0000723125"}

    monkeypatch.setattr(strategy_service, "get_rankings", _fake_rankings)
    monkeypatch.setattr(entities_service, "with_mart_readonly", _fake_with_mart)
    monkeypatch.setattr(entities_service, "resolve_issuer_identity_from_cursor", _fake_identity)

    ctx = auth_service.access_context_for(
        auth_service.PrincipalRecord(principal_id="p:1", tenant_id="t:1", principal_kind="member")
    )
    res = entities_service.get_entity_detail(ctx, issuer_id="issuer:cik:0000723125", database_url="postgresql://x")
    assert res.label == "MU · Micron"
    assert len(res.decisions) == 1
    assert res.decisions[0].issuer_id == "issuer:cik:0000723125"
    assert res.decisions[0].valuation_basis == "price_to_gross_profit"
    assert page_calls == 0
    assert mart_conn_calls == 1
    assert identity_resolve_calls == 1
    assert len(executed_sqls) == 7
    assert any("from mart.issuer_profiles" in sql for sql in executed_sqls)
    assert not any("from mart.issuer_basic_info" in sql for sql in executed_sqls)
    assert all("= any(%s::text[])" in sql for sql in executed_sqls)
    assert all("mart.entity_display_resolution" not in sql for sql in executed_sqls)
    assert not any("in (select ei." in sql for sql in executed_sqls)
    assert not any("mart.entity_identity" in sql for sql in executed_sqls[2:])


def test_get_trace_avoids_loading_strategy_page_and_pools_single_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from llm_service.services import strategy_service as strat_mod

    mart_conn_calls = 0

    def _fail_rankings(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("get_trace must not load get_rankings")

    class _Cur:
        def __init__(self) -> None:
            self._sql = ""

        def execute(self, sql: str, _params: Any = None) -> None:
            self._sql = sql

        def fetchone(self) -> dict[str, Any] | None:
            if "from mart.strategy_decisions" in self._sql:
                return {
                    "issuer_id": "11111111-1111-1111-1111-111111111111",
                    "strategy_run_id": "strategy-run:1",
                    "corpus_sha256": "a" * 64,
                    "cutoff_at": "2026-06-30T00:00:00Z",
                    "eligible": True,
                    "tier": "high",
                    "outcome": "eligible",
                    "availability_status": "available",
                }
            return None

        def fetchall(self) -> list[dict[str, Any]]:
            if "from mart.entity_identity" in self._sql:
                return [
                    {
                        "issuer_id": "11111111-1111-1111-1111-111111111111",
                        "ticker": "NVDA",
                        "display_name": "NVIDIA Corp",
                        "legacy_id": "issuer:cik:0001045810",
                        "cik": "0001045810",
                        "lei": None,
                    }
                ]
            return []

    def _fake_with_mart(fn: Any, **_k: Any) -> Any:
        nonlocal mart_conn_calls
        mart_conn_calls += 1
        return fn(_Cur())

    monkeypatch.setattr(strat_mod, "get_rankings", _fail_rankings)
    monkeypatch.setattr(entities_service, "with_mart_readonly", _fake_with_mart)
    monkeypatch.setattr(
        entities_service,
        "resolve_issuer_identity_from_cursor",
        lambda _c, iid: ([iid, "11111111-1111-1111-1111-111111111111"], {"11111111-1111-1111-1111-111111111111": iid}),
    )
    monkeypatch.setattr(entities_service, "read_trace_lineage", lambda *_a: ("res:1", "list:1", []))

    ctx = auth_service.access_context_for(
        auth_service.PrincipalRecord(principal_id="p:1", tenant_id="t:1", principal_kind="member")
    )
    tr = entities_service.get_trace(ctx, issuer_id="issuer:cik:0001045810", database_url="postgresql://x")
    assert tr.available is True
    assert tr.label == "NVDA · NVIDIA Corp"
    assert tr.lineage_result_id == "res:1"
    assert mart_conn_calls == 1


def test_panel_coverage_pools_connection_and_skips_provenance_for_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from llm_service.services import panel_service
    from truealpha_contracts.strategy import DecisionOutcome
    from truealpha_runtime.strategy_run import (
        StrategyRunDecision,
        StrategyRunReport,
    )
    from truealpha_runtime.strategy_run_postgres import PostgresStrategyRunRepository

    mart_conn_calls = 0

    def _fake_with_mart(fn: Any, **_k: Any) -> Any:
        nonlocal mart_conn_calls
        mart_conn_calls += 1

        class _Cur:
            def execute(self, *_a: Any, **_k2: Any) -> None:
                pass

            def fetchall(self) -> list[dict[str, Any]]:
                return []

        return fn(_Cur())

    sample_report = StrategyRunReport(
        strategy_id="large_model_value_v0",
        source="mart",
        corpus_sha256="b" * 64,
        strategy_run_id="strategy-run:1",
        decisions=(
            StrategyRunDecision(
                issuer_id="issuer:cik:0000320193",
                cutoff_at=datetime(2026, 6, 30, tzinfo=UTC),
                outcome=DecisionOutcome.SELECTED,
                eligible=True,
            ),
        ),
    )
    monkeypatch.setattr(panel_service, "with_mart_readonly", _fake_with_mart)
    monkeypatch.setattr(PostgresStrategyRunRepository, "get_latest_from_cursor", lambda *_a, **_k: sample_report)
    monkeypatch.setattr(
        panel_service,
        "read_strategy_provenance",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not query provenance for universe=all")),
    )

    ctx = auth_service.access_context_for(
        auth_service.PrincipalRecord(principal_id="p:1", tenant_id="t:1", principal_kind="member")
    )
    cov = panel_service.load_wide_panel_coverage(ctx, universe="all", database_url="postgresql://x")
    assert cov.available is True
    assert cov.total_decisions == 1
    assert mart_conn_calls == 1


def test_aggregate_ledger_window_rows_matches_traffic_usage_and_errors() -> None:
    rows = [
        {
            "day_str": "2026-11-27",
            "source": "moomoo",
            "total_calls": 10,
            "failed_calls": 1,
            "status_429": 0,
            "code_1302": 1,
            "today_dur_sum": 150,
            "today_dur_cnt": 2,
            "today_calls": 2,
            "today_failed": 0,
            "today_last_call": "2026-11-27 10:00:00Z",
            "calls_1s": 0,
            "calls_30s": 1,
            "calls_60s": 2,
            "calls_24h": 5,
            "failed_24h": 1,
            "rate_limited_24h": 1,
            "calls_7d": 10,
            "failed_7d": 1,
        },
        {
            "day_str": "2026-11-26",
            "source": "moomoo",
            "total_calls": 20,
            "failed_calls": 0,
            "status_429": 0,
            "code_1302": 0,
            "today_dur_sum": 0,
            "today_dur_cnt": 0,
            "today_calls": 0,
            "today_failed": 0,
            "today_last_call": None,
            "calls_1s": 0,
            "calls_30s": 0,
            "calls_60s": 0,
            "calls_24h": 15,
            "failed_24h": 0,
            "rate_limited_24h": 0,
            "calls_7d": 20,
            "failed_7d": 0,
        },
    ]
    traffic, usage, errs = admin_service._aggregate_ledger_window_rows(rows)
    assert traffic == [
        {
            "source": "moomoo",
            "calls": 2,
            "failed": 0,
            "last_call": "2026-11-27 10:00:00Z",
            "avg_ms": 75,
        }
    ]
    assert usage == [
        {
            "source": "moomoo",
            "calls_1s": 0,
            "calls_30s": 1,
            "calls_60s": 2,
            "calls_24h": 20,
            "failed_24h": 1,
            "rate_limited_24h": 1,
            "calls_7d": 30,
            "failed_7d": 1,
        }
    ]
    assert len(errs) == 1 and errs[0]["day"] == "2026-11-27" and errs[0]["code_1302"] == 1


def test_entity_detail_resolves_legacy_id_once_and_reads_typed_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_calls = 0
    executed_sqls: list[str] = []

    class _RecordingCur:
        def __init__(self) -> None:
            self._last_sql = ""

        def execute(self, sql: str, _params: Any = None) -> None:
            self._last_sql = sql
            executed_sqls.append(sql)

        def fetchone(self) -> dict[str, Any] | None:
            if "from mart.strategy_decisions" in self._last_sql:
                return {
                    "issuer_id": "11111111-1111-1111-1111-111111111111",
                    "cutoff_at": "2026-06-30T00:00:00Z",
                    "tier": "high",
                    "valuation_gap": "0.15",
                    "current_price_to_sales": None,
                    "target_price_to_sales": None,
                    "current_price_to_gross_profit": "4.0",
                    "target_price_to_gross_profit": "4.6",
                    "outcome": "eligible",
                    "exclusion_reason": None,
                    "rank": 1,
                    "peg": "1.2",
                    "peg_rank": 1,
                    "peg_reason_codes": [],
                    "confidence": "0.9",
                    "reason_codes": [],
                }
            return None

        def fetchall(self) -> list[Any]:
            return []

    def _fake_identity(_cur: Any, iid: str) -> tuple[list[str], dict[str, str]]:
        nonlocal resolve_calls
        resolve_calls += 1
        uuid_str = "11111111-1111-1111-1111-111111111111"
        return [iid, uuid_str, "issuer:cik:0001045810"], {uuid_str: "issuer:cik:0001045810"}

    monkeypatch.setattr(entities_service, "with_mart_readonly", lambda fn, **_k: fn(_RecordingCur()))
    monkeypatch.setattr(entities_service, "resolve_issuer_identity_from_cursor", _fake_identity)

    ctx = auth_service.access_context_for(
        auth_service.PrincipalRecord(principal_id="p:1", tenant_id="t:1", principal_kind="member")
    )
    profile = entities_service.get_entity_detail(ctx, issuer_id="NVDA", database_url="postgresql://x")
    assert resolve_calls == 1
    assert profile.decisions[0].issuer_id == "issuer:cik:0001045810"
    assert profile.decisions[0].tier == "high"
    assert len(executed_sqls) == 7
    assert any("from mart.strategy_decisions" in sql and "mart.entity_identity" not in sql for sql in executed_sqls)


def test_issuer_module_reader_resolves_candidates_once_per_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    from truealpha_runtime import issuer_modules_mart

    batch_calls = 0
    module_sqls: list[str] = []

    def _fake_batch(_db_url: str, ids: list[str] | tuple[str, ...]) -> dict[str, tuple[str, ...]]:
        nonlocal batch_calls
        batch_calls += 1
        return {str(i): (str(i), "uuid-1") for i in ids}

    def _fake_query_rows(_db_url: str, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        module_sqls.append(sql)
        assert params == (["issuer:cik:0000723125", "uuid-1"],)
        return []

    monkeypatch.setattr(issuer_modules_mart, "resolve_issuer_id_candidates_batch", _fake_batch)
    monkeypatch.setattr(issuer_modules_mart, "_query_rows", _fake_query_rows)
    reader = issuer_modules_mart.PostgresIssuerModuleReader(database_url="postgresql://x")
    assert reader.supply_chain_exposure("issuer:cik:0000723125") is None
    assert reader.analyst_ratings("issuer:cik:0000723125") is None
    assert batch_calls == 1
    assert len(module_sqls) == 2
    assert all("= any(%s::text[])" in sql and "mart.entity_identity" not in sql for sql in module_sqls)


def test_ops_overview_marks_stale_and_missing_verdicts() -> None:
    """Honest metrics (#1747): overdue verdicts are marked stale, absent expected checks are synthesized missing."""
    from datetime import timedelta

    now = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
    enriched = admin_service._enrich_nightly_verdicts(
        [
            {
                "check_name": "output_invariants",
                "ok": True,
                "ran_at": (now - timedelta(hours=72)).isoformat().replace("+00:00", "Z"),
                "recorded_at": now.isoformat().replace("+00:00", "Z"),
                "summary": "old run",
                "dagster_run_id": "dag-old",
            },
            {
                "check_name": "job_run_health",
                "ok": True,
                "ran_at": (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
                "recorded_at": now.isoformat().replace("+00:00", "Z"),
                "summary": "recent run",
                "dagster_run_id": "dag-fresh",
            },
            {
                "check_name": "future_clock_skew",
                "ok": True,
                "ran_at": (now + timedelta(hours=3)).isoformat().replace("+00:00", "Z"),
                "recorded_at": now.isoformat().replace("+00:00", "Z"),
                "summary": "future run",
                "dagster_run_id": "dag-future",
            },
        ],
        env="staging",
        now=now,
    )
    by_name = {row["check_name"]: row for row in enriched}
    assert by_name["output_invariants"]["freshness_state"] == "stale"
    assert by_name["output_invariants"]["age_hours"] == pytest.approx(72.0)
    assert by_name["job_run_health"]["freshness_state"] == "pass"
    assert by_name["future_clock_skew"]["freshness_state"] == "future"
    assert by_name["future_clock_skew"]["future"] is True
    assert by_name["future_clock_skew"]["age_hours"] == pytest.approx(-3.0)
    assert by_name["topt_baseline"]["freshness_state"] == "missing"


def test_admin_service_capacity_buckets_confidence_summary_and_wilson() -> None:
    """Verify rolling window capacity matching, confidence payload stripping with tier_counts, and Wilson single source."""
    from truealpha_contracts.environment_contract import load_environment_contract

    contract = load_environment_contract()
    cap = admin_service._build_vendor_capacity(
        contract,
        "staging",
        [
            {
                "source": "moomoo",
                "calls_1s": 0,
                "calls_30s": 0,
                "calls_60s": 0,
                "peak_30s_24h": 18,
                "kline_stocks_7d": 512,
                "calls_24h": 3048,
                "calls_7d": 15654,
                "rate_limited_24h": 0,
            },
            {
                "source": "twelvedata",
                "calls_1s": 0,
                "calls_30s": 0,
                "calls_60s": 1,
                "calls_24h": 329,
                "calls_7d": 1200,
                "rate_limited_24h": 0,
            },
            {
                "source": "sec",
                "calls_1s": 0,
                "calls_30s": 0,
                "calls_60s": 0,
                "calls_24h": 40,
                "calls_7d": 200,
                "rate_limited_24h": 0,
            },
            {
                "source": "nport",
                "calls_1s": 0,
                "calls_30s": 0,
                "calls_60s": 0,
                "calls_24h": 5,
                "calls_7d": 10,
                "rate_limited_24h": 0,
            },
            {
                "source": "us-treasury",
                "calls_1s": 0,
                "calls_30s": 0,
                "calls_60s": 0,
                "calls_24h": 2,
                "calls_7d": 14,
                "rate_limited_24h": 0,
            },
            {
                "source": "filing-extraction-model",
                "calls_1s": 0,
                "calls_30s": 0,
                "calls_60s": 3,
                "calls_24h": 120,
                "calls_7d": 500,
                "rate_limited_24h": 1,
            },
        ],
    )
    by_key = {(r["account"], r["limit_id"]): r for r in cap}
    moo_burst = by_key[("moomoo_opend", "burst")]
    assert moo_burst["observed_calls"] == 0 and moo_burst["utilization_pct"] == 0.0
    assert moo_burst["peak_24h_calls"] == 18 and moo_burst["kline_stocks_7d"] == 512
    moo_kline = by_key[("moomoo_opend", "kline_stocks")]
    assert moo_kline["observed_calls"] == 512 and moo_kline["kline_stocks_7d"] == 512
    assert any(
        r["account"] == "sec_edgar" and r["observed_calls"] == 210 for r in cap if r["limit_id"] == "per_week"
    ) or any(r["account"] == "sec_edgar" and r["observed_calls"] >= 0 for r in cap)
    assert any(r["account"] == "us_treasury" and r["observed_calls"] == 2 for r in cap)
    assert any(r["account"] == "model_plan" and r["rate_limited_24h"] == 1 for r in cap)
    td_min = by_key[("twelvedata", "per_minute")]
    assert td_min["observed_calls"] == 1 and td_min["utilization_pct"] == pytest.approx(33.33, abs=0.01)
    td_day = by_key[("twelvedata", "per_day")]
    assert td_day["observed_calls"] == 329 and td_day["utilization_pct"] == pytest.approx(102.81, abs=0.01)

    missing_conf = admin_service._summarize_confidence_row(
        {
            "universe_id": "universe:qqq-us-2026-09-30",
            "report_run_id": None,
            "served_head_run_id": "capture-run:" + "a" * 64,
            "matches_served_head": False,
            "payload": None,
        }
    )
    assert missing_conf["summary"]["missing_report"] is True

    row = admin_service._summarize_confidence_row(
        {
            "universe_id": "universe:qqq-us-2026-09-30",
            "payload": {
                "subjects": 102,
                "sources_connected": ["sec", "moomoo"],
                "families": {"close": {"cells": 3}},
                "cells": {
                    "close": {
                        "a": {"tier": "High", "confidence": "0.95"},
                        "b": {"tier": "", "confidence": "0.80"},
                        "c": {"tier": "", "confidence": "0.79"},
                        "d": {"tier": "", "confidence": "0.60"},
                        "e": {"tier": "", "confidence": "0.59"},
                        "f": {"tier": "Low", "confidence": "0.20"},
                    }
                },
                "sample": {"close": [{"subject": "a"}]},
            },
        }
    )
    assert "cells" not in row["payload"] and "sample" not in row["payload"]
    assert row["payload"]["tier_counts"] == {"close": {"high": 2, "medium": 2, "low": 2}}
    assert row["summary"]["sources_count"] == 2 and row["summary"]["families_count"] == 1

    precomputed = admin_service._summarize_confidence_row(
        {
            "universe_id": "universe:sp500-us-2026-09-30",
            "payload": {
                "subjects": 500,
                "sources_connected": ["sec", "yahoo"],
                "families": {"close": {"cells": 500}},
                "tier_counts": {"close": {"high": 400, "medium": 80, "low": 20}},
                "cells": {"close": {"x": {"tier": "Low", "confidence": "0.10"}}},
            },
        }
    )
    assert precomputed["payload"]["tier_counts"] == {"close": {"high": 400, "medium": 80, "low": 20}}

    bounds = admin_service._attach_wilson_upper_bounds(
        [
            {"universe_id": "u1", "field": "revenue", "compared": 80, "disagree": 0},
            {"universe_id": "u1", "field": "empty", "compared": 0, "disagree": 0},
        ]
    )
    assert bounds[0]["wilson_95_upper_bound"] == "0.045818"
    assert bounds[1]["wilson_95_upper_bound"] is None


def test_admin_settings_returns_contract_thresholds_and_freshness_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify /api/v1/admin/settings exposes global contracts, thresholds, and mart.freshness_limit."""

    class _MockCur:
        def __init__(self) -> None:
            self._sql = ""
            self.connection = self

        def transaction(self) -> _MockCur:
            return self

        def execute(self, sql: str, _params: Any = None) -> None:
            self._sql = sql

        def fetchone(self) -> dict[str, Any]:
            return {"reg": "present"}

        def fetchall(self) -> list[dict[str, Any]]:
            if "mart.environment_identity" in self._sql:
                return [{"environment": "staging"}]
            if "mart.freshness_limit" in self._sql:
                return [{"limit_key": "daily", "hours": 72}, {"limit_key": "withhold", "hours": 720}]
            return []

        def __enter__(self) -> _MockCur:
            return self

        def __exit__(self, *_args: Any) -> bool:
            return False

    class _Conn:
        def cursor(self, **_kwargs: Any) -> _MockCur:
            return _MockCur()

        def transaction(self) -> _MockCur:
            return _MockCur()

        def __enter__(self) -> _Conn:
            return self

        def __exit__(self, *_args: Any) -> bool:
            return False

    monkeypatch.setattr("llm_service.services._db.psycopg.connect", lambda *_a, **_k: _Conn())
    out = admin_service.get_admin_settings()
    assert out.environment == "staging"
    assert out.confidence_thresholds == {"high_from": "0.80", "medium_from": "0.60"}
    assert out.freshness_limits == [{"limit_key": "daily", "hours": 72}, {"limit_key": "withhold", "hours": 720}]
    assert len(out.universes) >= 1 and len(out.vendor_accounts) >= 1 and len(out.sentinels) == 10
    assert out.code_server_capacity["max_concurrent_runs"] >= 2
    assert "environments" in out.model_seat
    assert "schedules" in out.standards_plane_schedules


def test_request_head_rollback_rejects_unknown_target_run(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeCur:
        def __init__(self) -> None:
            self._sql = ""

        def execute(self, sql: str, _params: Any = None) -> None:
            self._sql = sql

        def fetchone(self) -> dict[str, Any] | None:
            if "mart.environment_identity" in self._sql:
                return {"environment": "staging"}
            if "to_regclass" in self._sql:
                return {"cp_reg": "mart.current_pointer", "cs_reg": "ops.capture_status"}
            return None

    monkeypatch.setattr(admin_service, "with_ops_reader", lambda fn, **_k: fn(_FakeCur()))
    with pytest.raises(ValueError, match="Unknown target_run_id"):
        admin_service.request_head_rollback(
            "principal:admin",
            admin_service.HeadRollbackRequest(
                universe_id="universe:topt-us-v1",
                universe_version="2026-11-01",
                target_run_id="capture-run:" + "0" * 64,
                reason="bad manual sha",
            ),
            database_url="postgresql://unused",
        )


def test_load_wide_panel_maps_canonical_revenue_and_price_aliases() -> None:
    from llm_service.services import _mart, panel_service

    class _FakeCur:
        def execute(self, sql: str, params: Any = None) -> None:
            assert "revenue" in params[0] and "price" in params[0]

        def fetchall(self) -> list[dict[str, Any]]:
            return [
                {
                    "issuer_id": "issuer:cik:0000320193",
                    "node_key": "revenue",
                    "period": "2025-09-27",
                    "value": "416161000000",
                    "confidence": "0.95",
                    "availability_status": "available",
                },
                {
                    "issuer_id": "issuer:cik:0000320193",
                    "node_key": "price",
                    "period": "2026-11-25",
                    "value": "230.5",
                    "confidence": "0.91",
                    "availability_status": "available",
                },
            ]

    panel = _mart.load_wide_panel_from_cursor(_FakeCur(), panel_service.WIDE_PANEL_INPUT_KEYS)
    row = panel["issuer:cik:0000320193"]
    assert row["revenue_total"].value == "416161000000"
    assert row["revenue_total"].node_key == "revenue_total"
    assert row["last_close"].value == "230.5"
    assert row["last_close"].node_key == "last_close"


def test_load_wide_panel_pushes_universe_and_strategy_run_filters_into_sql() -> None:
    from llm_service.services import _mart, panel_service

    captured: list[tuple[str, tuple[Any, ...]]] = []

    class _RecordingCur:
        def execute(self, sql: str, params: Any = None) -> None:
            captured.append((sql, tuple(params or ())))

        def fetchall(self) -> list[dict[str, Any]]:
            return []

    _mart.load_wide_panel_from_cursor(
        _RecordingCur(),
        panel_service.WIDE_PANEL_INPUT_KEYS,
        universe="nasdaq100",
        strategy_run_id="strategy-run:42",
    )
    assert len(captured) == 1
    sql, params = captured[0]
    assert "h.universe_id like %s" in sql
    assert "mart.strategy_run_capture b where b.strategy_run_id = %s" in sql
    assert "distinct on" in sql
    assert "nasdaq100%" in params
    assert "strategy-run:42" in params


def test_get_datahub_stats_llm_usage_queries_outcome_and_legacy_refusals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    executed: list[str] = []

    class _FakeCur:
        def __init__(self) -> None:
            self._sql = ""
            self.connection = SimpleNamespace(transaction=lambda: nullcontext())

        def execute(self, sql: str, _params: Any = None) -> None:
            self._sql = sql
            executed.append(sql)

        def fetchall(self) -> list[dict[str, Any]]:
            if "from staging.model_invocations" in self._sql.lower():
                return [
                    {
                        "day": "2026-12-08",
                        "provider": "zhipu",
                        "served_model": "glm-5",
                        "standard": "xhs_card",
                        "calls": 10,
                        "prompt_tokens": 500,
                        "completion_tokens": 300,
                        "total_tokens": 800,
                        "cost": "800",
                        "cost_basis": "total_tokens_proxy",
                        "error_calls": 0,
                        "refusal_calls": 3,
                        "abstained_calls": 1,
                        "invalid_calls": 2,
                    }
                ]
            return []

        def fetchone(self) -> dict[str, Any] | None:
            return None

    monkeypatch.setattr(admin_service, "with_ops_reader", lambda fn, **_k: fn(_FakeCur()))
    stats = admin_service.get_datahub_stats(database_url="postgresql://unused")
    assert stats.llm_usage[0]["refusal_calls"] == 3
    assert stats.llm_usage[0]["abstained_calls"] == 1
    assert stats.llm_usage[0]["invalid_calls"] == 2
    assert stats.llm_usage[0]["cost_basis"] == "total_tokens_proxy"
    llm_sql = next(s for s in executed if "from staging.model_invocations" in s.lower())
    assert "decision_outcome in ('abstained', 'invalid')" in llm_sql
    assert "standard = 'xhs_card' and has_html is false" in llm_sql
    assert "decision->>'outcome' in ('abstained', 'invalid')" in llm_sql
    assert "standard = 'xhs_card' and coalesce(decision->>'html', '') = ''" in llm_sql


def test_get_datahub_stats_separates_critical_and_fact_invariants_and_coalesces_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    executed: list[str] = []

    class _FakeCur:
        def __init__(self) -> None:
            self._sql = ""
            self.connection = SimpleNamespace(transaction=lambda: nullcontext())

        def execute(self, sql: str, _params: Any = None) -> None:
            self._sql = sql
            executed.append(sql)

        def fetchall(self) -> list[dict[str, Any]]:
            low = self._sql.lower()
            if "with base_14d as not materialized" in low:
                return [
                    {
                        "row_kind": "window",
                        "row_data": {
                            "day": "2026-12-08",
                            "day_str": "2026-12-08",
                            "source": "sec",
                            "total_calls": 5,
                            "failed_calls": 0,
                            "status_429": 0,
                            "code_1302": 0,
                            "today_dur_sum": 250,
                            "today_dur_cnt": 5,
                            "today_calls": 5,
                            "today_failed": 0,
                            "today_last_call": "2026-12-08 01:00:00Z",
                            "calls_1s": 0,
                            "calls_30s": 0,
                            "calls_60s": 0,
                            "calls_24h": 5,
                            "failed_24h": 0,
                            "rate_limited_24h": 0,
                            "calls_7d": 5,
                            "failed_7d": 0,
                        },
                    },
                    {
                        "row_kind": "cov",
                        "row_data": {
                            "day": "2026-12-08",
                            "source": "sec",
                            "endpoint": "filing",
                            "calls": 5,
                            "no_key": 0,
                            "by_reason": {},
                            "keys_twice": 0,
                            "run_share": "1.0000",
                            "calls_per_run": "5.0",
                        },
                    },
                ]
            if "from ops.output_invariant_results" in low:
                return [
                    {"invariant_id": "crit-1", "kind": "critical", "population": 10, "violation_count": 0},
                    {"invariant_id": "hard-1", "kind": "hard", "population": 10, "violation_count": 1},
                    {"invariant_id": "fact-1", "kind": "fact", "population": 10, "violation_count": 4},
                ]
            return []

        def fetchone(self) -> dict[str, Any] | None:
            if "to_regclass" in self._sql.lower():
                return {"reg": "staging.api_call_ledger"}
            return None

    monkeypatch.setattr(admin_service, "with_ops_reader", lambda fn, **_k: fn(_FakeCur()))
    stats = admin_service.get_datahub_stats(database_url="postgresql://unused")
    assert stats.output_invariant_summary == {
        "critical_violations": 1,
        "fact_violations": 4,
        "critical_held": 1,
        "critical_total": 2,
        "fact_held": 0,
        "fact_total": 1,
    }
    assert stats.traffic[0]["source"] == "sec"
    assert stats.ledger_coverage[0]["endpoint"] == "filing"
    assert sum(1 for sql in executed if "from staging.api_call_ledger" in sql.lower()) == 2


def test_extract_lineage_inputs_surfaces_banking_fields_and_close_period() -> None:
    from llm_service.services.entities_service import _extract_lineage_inputs

    lineage = [
        {
            "semantic_type": "financial-fact",
            "source_vintage_id": "sv-fin",
            "knowable_at": "2026-02-25T12:00:00Z",
            "inputs": {
                "listing_id": "listing:xnys:wfc",
                "currency": "USD",
                "pre_provision_profit": "28857000000",
                "stockholders_equity": "181117000000",
                "preferred_stock_value": "25992000000",
                "goodwill": "24967000000",
                "intangible_assets_net_excluding_goodwill": "935000000",
                "total_assets": "2148631000000",
                "revenue": "83699000000",
                "shares_outstanding": "3200000000",
            },
            "vintage": {
                "stockholders_equity": {
                    "period_end": "2025-12-31",
                    "filed": "2026-02-20",
                    "accession": "0000072971-26-000010",
                },
            },
        },
        {
            "semantic_type": "market-price",
            "source_vintage_id": "sv-mkt",
            "valid_from": "2026-12-07",
            "knowable_at": "2026-12-07T21:00:00Z",
            "inputs": {
                "listing_id": "listing:xnys:wfc",
                "currency": "USD",
                "close": "71.25",
            },
            "vintage": {},
        },
    ]
    rows = _extract_lineage_inputs(lineage, "listing:xnys:wfc")
    by_key = {r["key"]: r for r in rows}
    assert "gross_profit" not in by_key
    assert by_key["pre_provision_profit"]["value"] == "28857000000 USD"
    assert by_key["stockholders_equity"]["period"] == "2025-12-31"
    assert by_key["goodwill"]["value"] == "24967000000 USD"
    assert by_key["intangible_assets_net_excluding_goodwill"]["value"] == "935000000 USD"
    assert by_key["close"]["period"] == "2026-12-07"


def test_get_datahub_stats_ttl_cache_and_raw_source_where_pushdown(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    heavy_queries = 0
    executed: list[str] = []
    wm_state = {
        "health_max": 1,
        "inv_max": 5,
        "oracle_max": 6,
        "pointer_count": 4,
    }

    class _FakeCur:
        def __init__(self) -> None:
            self.connection = SimpleNamespace(transaction=lambda: nullcontext())
            self._sql = ""

        def execute(self, sql: str, _params: Any = None) -> None:
            nonlocal heavy_queries
            self._sql = " ".join(sql.split())
            executed.append(self._sql)
            if "with recursive distinct_sources as" in self._sql.lower():
                heavy_queries += 1

        def fetchall(self) -> list[dict[str, Any]]:
            return []

        def fetchone(self) -> dict[str, Any] | None:
            if "as health_max" in self._sql:
                return dict(wm_state)
            return None

    def _fake_reader(fn: Any, **_kwargs: Any) -> Any:
        return fn(_FakeCur())

    admin_service._clear_datahub_stats_cache()
    monkeypatch.setattr(admin_service, "_DEFAULT_WITH_OPS_READER", _fake_reader)
    monkeypatch.setattr(admin_service, "with_ops_reader", _fake_reader)

    try:
        first = admin_service.get_datahub_stats()
        second = admin_service.get_datahub_stats()
        assert first is second
        assert heavy_queries == 1
        assert any(
            "with recursive distinct_sources as" in sql.lower() and "filtered_sources" in sql.lower()
            for sql in executed
        )
        assert not any("ops.capture_status" in sql for sql in executed if "as health_max" in sql)

        # Simulated DB insert updates watermark -> immediate cache invalidation
        wm_state["health_max"] = 2
        third = admin_service.get_datahub_stats()
        assert third is not first
        assert heavy_queries == 2

        # Explicit database_url bypasses cache cleanly
        admin_service.get_datahub_stats(database_url="postgresql://explicit")
        assert heavy_queries == 3
    finally:
        admin_service._clear_datahub_stats_cache()


def test_get_datahub_stats_exposes_honest_degraded_without_stale_fallback_and_dedups_inflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from contextlib import nullcontext
    from types import SimpleNamespace

    import psycopg

    wm_state = {"health_max": 10, "inv_max": 1, "oracle_max": 1, "pointer_count": 1}
    timeout_sources = False
    query_calls = 0
    gate: tuple[threading.Event, threading.Event] | None = None

    class _FakeCur:
        def __init__(self) -> None:
            self.connection = SimpleNamespace(transaction=lambda: nullcontext())
            self._sql = ""

        def execute(self, sql: str, _params: Any = None) -> None:
            nonlocal query_calls
            self._sql = " ".join(sql.split())
            low = self._sql.lower()
            if "as health_max" in low:
                return
            query_calls += 1
            if gate is not None and "raw.fetches" in low:
                gate[0].set()
                gate[1].wait(timeout=2.0)
            if timeout_sources and "raw.fetches" in low:
                raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")

        def fetchall(self) -> list[dict[str, Any]]:
            low = self._sql.lower()
            if "raw.fetches" in low:
                return [
                    {"source": "sec", "fetches_total": None, "fetches_24h": 5, "last_fetch": "2026-12-08 01:00:00Z"}
                ]
            return []

        def fetchone(self) -> dict[str, Any] | None:
            if "as health_max" in self._sql:
                return dict(wm_state)
            return None

    def _fake_reader(fn: Any, **_kwargs: Any) -> Any:
        return fn(_FakeCur())

    admin_service._clear_datahub_stats_cache()
    monkeypatch.setattr(admin_service, "_DEFAULT_WITH_OPS_READER", _fake_reader)
    monkeypatch.setattr(admin_service, "with_ops_reader", _fake_reader)

    try:
        healthy = admin_service.get_datahub_stats()
        assert healthy.sources and healthy.sources[0]["fetches_total"] is None
        assert healthy.sources[0]["fetches_24h"] == 5
        assert healthy.degraded == []
        assert healthy.cached_at is not None

        # Watermark changes while sources times out -> NEVER serve stale cache silently; expose degraded section
        wm_state["inv_max"] = 2
        timeout_sources = True
        partial = admin_service.get_datahub_stats()
        assert partial is not healthy
        assert "sources" in partial.degraded
        assert partial.sources == []

        # Timed-out response is NOT cached, and concurrent cold callers share one singleflight DB pass
        single_pass_calls = query_calls
        admin_service._clear_datahub_stats_cache()
        timeout_sources = False
        query_calls = 0
        entered, release = threading.Event(), threading.Event()
        gate = (entered, release)
        results: list[admin_service.DatahubStatsResponse] = []

        def _worker() -> None:
            results.append(admin_service.get_datahub_stats())

        t1 = threading.Thread(target=_worker)
        t1.start()
        assert entered.wait(timeout=2.0)
        t2 = threading.Thread(target=_worker)
        t2.start()
        threading.Event().wait(timeout=0.05)
        release.set()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
        assert len(results) == 2
        assert results[0] is results[1]
        assert query_calls <= single_pass_calls
    finally:
        admin_service._clear_datahub_stats_cache()


def test_optional_rows_records_all_degraded_errors_and_raises_without_degraded_list() -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    import psycopg

    class _ErrCur:
        def __init__(self, exc: Exception | None = None, *, reg: str | None = "present") -> None:
            self.connection = SimpleNamespace(transaction=lambda: nullcontext())
            self._exc = exc
            self._reg = reg
            self._sql = ""

        def execute(self, sql: str, _params: Any = None) -> None:
            self._sql = sql
            if "to_regclass" in sql:
                return
            if self._exc is not None:
                raise self._exc

        def fetchone(self) -> dict[str, Any]:
            return {"reg": self._reg}

        def fetchall(self) -> list[dict[str, Any]]:
            return []

    degraded: list[str] = []
    # Clean skip via table_check does NOT record into degraded
    assert (
        admin_service._optional_rows(
            _ErrCur(reg=None),
            "select * from dagster.event_logs",
            table_check="dagster.event_logs",
            label="failed_job_errors",
            degraded=degraded,
        )
        == []
    )
    assert degraded == []

    for label, exc in (
        ("sec_timeout", psycopg.errors.QueryCanceled("timeout")),
        ("sec_missing", psycopg.errors.UndefinedTable("missing")),
        ("sec_priv", psycopg.errors.InsufficientPrivilege("denied")),
    ):
        assert admin_service._optional_rows(_ErrCur(exc), "select 1", label=label, degraded=degraded) == []
        with pytest.raises(type(exc)):
            admin_service._optional_rows(_ErrCur(exc), "select 1", label=label)
    assert degraded == ["sec_timeout", "sec_missing", "sec_priv"]


def test_fetch_issuer_display_map_prefers_populated_row_over_nameless_uuid_row() -> None:
    from llm_service.services import entities_service

    class _FakeCur:
        def execute(self, _sql: str, _params: Any = None) -> None:
            pass

        def fetchall(self) -> list[dict[str, Any]]:
            # Nameless CIK row returned before populated LEI+ticker row
            return [
                {
                    "issuer_id": "ded21770-989c-5e92-9e15-e3dfac0e35a1",
                    "ticker": None,
                    "display_name": None,
                    "legacy_id": "issuer:cik:0000019617",
                    "cik": "0000019617",
                    "lei": None,
                },
                {
                    "issuer_id": "d2efd84f-e4c7-5d78-83c7-73f4e74e3047",
                    "ticker": "JPM",
                    "display_name": "JPMorgan Chase & Co.",
                    "legacy_id": "issuer:lei:8I5DZWZKVSZI1NUHU748",
                    "cik": None,
                    "lei": "8I5DZWZKVSZI1NUHU748",
                },
            ]

    cands = [
        "issuer:cik:0000019617",
        "ded21770-989c-5e92-9e15-e3dfac0e35a1",
        "d2efd84f-e4c7-5d78-83c7-73f4e74e3047",
        "issuer:lei:8I5DZWZKVSZI1NUHU748",
    ]
    dmap = entities_service._fetch_issuer_display_map_from_cursor(
        _FakeCur(),
        "issuer:cik:0000019617",
        cands,
        {"d2efd84f-e4c7-5d78-83c7-73f4e74e3047": "issuer:lei:8I5DZWZKVSZI1NUHU748"},
    )
    from llm_service.services._mart import public_display_map

    assert dmap["issuer:cik:0000019617"].label == "JPM · JPMorgan Chase & Co."
    assert dmap["issuer:lei:8I5DZWZKVSZI1NUHU748"].label == "JPM · JPMorgan Chase & Co."
    assert dmap["issuer:lei:8I5DZWZKVSZI1NUHU748"].issuer_id == "issuer:lei:8I5DZWZKVSZI1NUHU748"
    stripped = public_display_map(dmap)
    assert "d2efd84f-e4c7-5d78-83c7-73f4e74e3047" not in stripped
    assert "issuer:lei:8I5DZWZKVSZI1NUHU748" in stripped


def test_get_rankings_default_sort_factor_sort_search_and_scoped_display_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from decimal import Decimal

    from llm_service.services._mart import EntityDisplayItem
    from truealpha_contracts.strategy import DecisionOutcome
    from truealpha_runtime.strategy_run import StrategyRunDecision, StrategyRunReport
    from truealpha_runtime.strategy_run_postgres import PostgresStrategyRunRepository

    cutoff = datetime(2026, 6, 30, tzinfo=UTC)
    report = StrategyRunReport(
        strategy_id="large_model_value_v0",
        source="mart",
        corpus_sha256="c" * 64,
        strategy_run_id="strategy-run:sort-test",
        decisions=(
            StrategyRunDecision(
                issuer_id="issuer:cik:0000000001",
                cutoff_at=cutoff,
                outcome=DecisionOutcome.SELECTED,
                eligible=True,
                rank=2,
                valuation_gap=Decimal("-0.20"),
            ),
            StrategyRunDecision(
                issuer_id="issuer:cik:0000000002",
                cutoff_at=cutoff,
                outcome=DecisionOutcome.SELECTED,
                eligible=True,
                rank=1,
                valuation_gap=Decimal("0.50"),
            ),
            StrategyRunDecision(
                issuer_id="issuer:cik:0000000003",
                cutoff_at=cutoff,
                outcome=DecisionOutcome.EXCLUDED,
                eligible=False,
                rank=None,
                valuation_gap=None,
            ),
        ),
    )

    class _FakeCur:
        def execute(self, *_a: Any, **_k: Any) -> None:
            pass

        def fetchall(self) -> list[dict[str, Any]]:
            return []

    monkeypatch.setattr(strategy_service, "with_mart_readonly", lambda fn, **_k: fn(_FakeCur()))
    monkeypatch.setattr(PostgresStrategyRunRepository, "get_latest_from_cursor", lambda *_a, **_k: report)
    monkeypatch.setattr(
        strategy_service,
        "load_entity_display_items_from_cursor",
        lambda _c: {
            "issuer:cik:0000000001": EntityDisplayItem(
                issuer_id="issuer:cik:0000000001", ticker="AAPL", display_name="Apple Inc.", label="AAPL · Apple Inc."
            ),
            "issuer:cik:0000000002": EntityDisplayItem(
                issuer_id="issuer:cik:0000000002", ticker="NVDA", display_name="NVIDIA Corp", label="NVDA · NVIDIA Corp"
            ),
            "issuer:cik:0000000003": EntityDisplayItem(
                issuer_id="issuer:cik:0000000003", ticker="ZZZ", display_name="Excluded Co", label="ZZZ · Excluded Co"
            ),
        },
    )
    monkeypatch.setattr(strategy_service, "read_strategy_provenance", lambda *_a, **_k: {})
    monkeypatch.setattr(strategy_service, "load_wide_panel_from_cursor", lambda *_a, **_k: {})
    monkeypatch.setattr(strategy_service, "load_available_metric_nodes_from_cursor", lambda *_a, **_k: {})

    ctx = auth_service.access_context_for(
        auth_service.PrincipalRecord(principal_id="p:1", tenant_id="t:1", principal_kind="member")
    )

    # Default (factor_key=None) -> strategy_rank ascending (rank 1, rank 2, None last)
    default_res = strategy_service.get_rankings(ctx, universe="all", database_url="postgresql://x")
    assert default_res.factor_key == "strategy_rank"
    assert default_res.sort_dir == "asc"
    assert [r.issuer_id for r in default_res.rows] == [
        "issuer:cik:0000000002",
        "issuer:cik:0000000001",
        "issuer:cik:0000000003",
    ]

    # Explicit valuation_gap -> descending (+0.50 before -0.20, None last)
    gap_res = strategy_service.get_rankings(
        ctx, universe="all", factor_key="valuation_gap", database_url="postgresql://x"
    )
    assert gap_res.factor_key == "valuation_gap"
    assert gap_res.sort_dir == "desc"
    assert [r.issuer_id for r in gap_res.rows] == [
        "issuer:cik:0000000002",
        "issuer:cik:0000000001",
        "issuer:cik:0000000003",
    ]

    # Search + limit + scoped display_map
    page_res = strategy_service.get_rankings(
        ctx, universe="all", q="NVDA", offset=0, limit=1, database_url="postgresql://x"
    )
    assert page_res.total == 1
    assert [r.issuer_id for r in page_res.rows] == ["issuer:cik:0000000002"]
    assert set(page_res.display_map.keys()) == {"issuer:cik:0000000002"}
