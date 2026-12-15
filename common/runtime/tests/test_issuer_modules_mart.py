"""Module 3 and module 4 reads against a real Postgres (#42).

The seed comes from `tests/fixtures/issuer_modules_parity.json`, the canon the App twin also
reads. One served run holds the expected rows; one unserved run holds a newer, available
decoy. A read that drops the `mart.served_head` pin returns the decoy and fails here.

Each test runs inside one transaction that is rolled back: the readers open their own
connection per call, so `psycopg.connect` is redirected onto the test's connection (the
technique of test_strategy_run_parity_conformance.py). `session_replication_role = replica`
lets the pointer name a capture run without the evidence-graph rows behind it.
"""

from __future__ import annotations

import importlib.util
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from truealpha_contracts.execution import AvailabilityStatus
from truealpha_runtime.access import AccessContext, AuthenticationMethod, PrincipalKind
from truealpha_runtime.issuer_modules_mart import PostgresIssuerModuleReader
from truealpha_runtime.research_report import (
    ReportSectionKind,
    ResearchReportKind,
    ResearchReportRequest,
    build_research_report,
)
from truealpha_runtime.research_report_mart import MartResearchReadRepository

pytestmark = pytest.mark.deps

_SEED_PATH = Path(__file__).parent / "fixtures" / "issuer_modules_parity.py"
_SPEC = importlib.util.spec_from_file_location("issuer_modules_parity_seed", _SEED_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_SEED = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_SEED)
CANON = _SEED.CANON
_HASH64 = "e" * 64
_CUTOFF = datetime(2026, 6, 30, 23, 59, 59, tzinfo=UTC)


class _BorrowedConnection:
    """The reader's per-call connection, redirected onto the test's transaction."""

    def __init__(self, real: psycopg.Connection) -> None:
        self._real = real

    def __enter__(self) -> _BorrowedConnection:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def cursor(self, **kwargs: Any) -> psycopg.Cursor[Any]:
        return self._real.cursor(**kwargs)


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch):
    from truealpha_runtime.testing import skip_or_fail

    url = os.environ.get("DATABASE_URL")
    if not url:
        skip_or_fail("DATABASE_URL must be explicitly provided for the module read tests")
        return
    try:
        connection = psycopg.connect(url, connect_timeout=3, autocommit=False)
    except psycopg.OperationalError as error:
        pytest.fail(f"configured Postgres is unreachable: {error}", pytrace=False)
    try:
        connection.execute("set local session_replication_role = replica")
        monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: _BorrowedConnection(connection))
        yield connection
    finally:
        connection.rollback()
        connection.close()


def _seed_module_rows(connection: psycopg.Connection) -> None:
    _SEED.seed_module_rows(connection)


def _seed_served_head(connection: psycopg.Connection) -> None:
    _SEED.seed_served_head(connection)


def test_the_reader_returns_the_served_row_and_not_the_newer_decoy(database: psycopg.Connection) -> None:
    _seed_module_rows(database)
    _seed_served_head(database)
    reader = PostgresIssuerModuleReader(database_url="postgresql://borrowed")

    supply_chain = reader.supply_chain_exposure(CANON["issuer_id"])
    analyst = reader.analyst_ratings(CANON["issuer_id"])

    assert supply_chain is not None and analyst is not None
    assert supply_chain.model_dump(mode="json") == CANON["supply_chain_exposure"]["expected"]
    assert analyst.model_dump(mode="json") == CANON["analyst_ratings"]["expected"]


def test_no_served_run_means_no_row(database: psycopg.Connection) -> None:
    """Rows exist, but no head serves their run: the read answers None, never a bare latest."""
    _seed_module_rows(database)
    reader = PostgresIssuerModuleReader(database_url="postgresql://borrowed")

    assert reader.supply_chain_exposure(CANON["issuer_id"]) is None
    assert reader.analyst_ratings(CANON["issuer_id"]) is None


def _seed_strategy_decision(connection: psycopg.Connection, *, peg: str, peg_rank: int) -> None:
    run_id = "strategy-run:" + uuid.uuid4().hex + "0" * 32
    connection.execute(
        """insert into mart.strategy_runs
           (strategy_run_id, content_sha256, strategy_key, strategy_version, definition_content_sha256,
            corpus_sha256, claim_ceiling, executed_at)
           values (%s, %s, 'large_model_value_v0', 'v0', %s, %s, 'preview', '2999-12-31T00:00:00Z')""",
        (run_id, _HASH64, _HASH64, _HASH64),
    )
    connection.execute(
        """insert into mart.strategy_decisions
           (strategy_decision_id, content_sha256, strategy_run_id, issuer_id, cutoff_at,
            capital_adjusted_labor_efficiency, tier, current_price_to_sales, target_price_to_sales,
            valuation_gap, eligible, outcome, exclusion_reason, rank, target_weight, peg, peg_rank)
           values (%s, %s, %s, %s, %s, '272539.18', 'large_model_native', '12.5', '18.75', '0.5',
                   true, 'selected', null, 1, '1.0', %s, %s)""",
        (
            "strategy-decision:" + uuid.uuid4().hex + "0" * 32,
            _HASH64,
            run_id,
            CANON["issuer_id"],
            _CUTOFF,
            peg,
            peg_rank,
        ),
    )
    tok = uuid.uuid4().hex + "0" * 32
    connection.execute(
        "insert into mart.strategy_run_capture_bindings (capture_run_id, strategy_run_id, bound_by) "
        "values (%s, %s, 'tick') on conflict do nothing",
        (CANON["served_run_id"], run_id),
    )
    connection.execute(
        "insert into mart.current_pointer (pointer_id, content_sha256, environment, universe_id, universe_version, "
        "factor_id, target_run_id, sequence, previous_run_id, advanced_at) "
        "values (%s, %s, (select environment from mart.environment_identity), 'universe:topt-us-2026-03-31', "
        "%s, 'gross_profit_per_employee', %s, 0, null, now())",
        (f"current-pointer:{tok}", tok, f"v1-{tok[:8]}", CANON["served_run_id"]),
    )


def _context() -> AccessContext:
    now = datetime.now(UTC)
    return AccessContext(
        context_id="ctx:test",
        principal_id="principal:test",
        tenant_id="tenant:test",
        session_id="session:test",
        authentication_method=AuthenticationMethod.SERVICE_IDENTITY,
        principal_kind=PrincipalKind.SERVICE,
        issued_at=now,
        expires_at=now + timedelta(hours=1),
    )


def test_the_deployed_reader_fills_peg_supply_chain_and_analyst_sections_from_mart(
    database: psycopg.Connection,
) -> None:
    """#42: through `MartResearchReadRepository(database_url=...)`, the construction the MCP
    server uses. Before #42 these three sections always read "not materialized"."""
    _seed_module_rows(database)
    _seed_served_head(database)
    _seed_strategy_decision(database, peg="1.2300", peg_rank=4)

    report = build_research_report(
        ResearchReportRequest(
            report_kind=ResearchReportKind.COMPANY, target_entity_ids=(CANON["issuer_id"],), cutoff_at=_CUTOFF
        ),
        MartResearchReadRepository(database_url="postgresql://borrowed"),
        context=_context(),
    )
    sections = {section.section_kind: section for section in report.subjects[0].sections}

    peg = sections[ReportSectionKind.PEG_CONVENTIONS]
    assert peg.availability is AvailabilityStatus.AVAILABLE
    assert {result.label: result.value for result in peg.results} == {"peg": "1.2300", "peg_rank": "4"}

    supply_chain = sections[ReportSectionKind.SUPPLY_CHAIN]
    expected = CANON["supply_chain_exposure"]["expected"]
    assert supply_chain.availability is AvailabilityStatus.AVAILABLE
    assert supply_chain.reason_codes == tuple(expected["reason_codes"])
    assert {result.label: result.value for result in supply_chain.results}["exposure_score"] == "0.4200"
    assert all(result.trace is not None and CANON["served_run_id"] in result.trace.reference_id
               for result in supply_chain.results)  # fmt: skip

    analyst = sections[ReportSectionKind.ANALYST_HISTORY]
    assert analyst.availability is AvailabilityStatus.AVAILABLE
    assert {result.label: result.value for result in analyst.results}["consensus_rating"] == "4.3500"
    assert all(str(result.cutoff_at.date()) == "2026-06-30" for result in analyst.results)


def test_resolve_issuer_id_candidates_batch_executes_against_live_entity_identity(database: psycopg.Connection) -> None:
    from truealpha_runtime.issuer_modules_mart import resolve_issuer_id_candidates_batch

    _seed_module_rows(database)
    minted = database.execute(
        "select staging.entity_mint('issuer', 'legacy-id', 'issuer:lei:549300S4KLFTLO7GSQ80', 'test')::text"
    ).fetchone()
    assert minted is not None
    entity_uuid = str(minted[0])
    database.execute(
        """
        insert into staging.entity_aliases
            (entity_id, scheme, value, valid_from, valid_to, transaction_time, source, raw_ref, method, confidence, mapping_version)
        values
            (%s::uuid, 'legacy-id', 'issuer:lei:549300S4KLFTLO7GSQ80', '2020-01-01', null, '2020-01-01T00:00:00Z', 'test', 'raw:test', 'asserted', 0.95, 'v1'),
            (%s::uuid, 'cik', '0001045810', '2020-01-01', null, '2020-01-01T00:00:00Z', 'test', 'raw:test', 'asserted', 0.95, 'v1'),
            (%s::uuid, 'lei', '549300S4KLFTLO7GSQ80', '2020-01-01', null, '2020-01-01T00:00:00Z', 'test', 'raw:test', 'asserted', 0.95, 'v1')
        on conflict do nothing
        """,
        (entity_uuid, entity_uuid, entity_uuid),
    )
    from truealpha_runtime.mart_refresh import MART_ENTITY_IDENTITY, refresh_mart_materialized_views

    refresh_mart_materialized_views(database, (MART_ENTITY_IDENTITY,))

    batch = resolve_issuer_id_candidates_batch(
        "postgresql://borrowed",
        ["0001045810", "UNKNOWN_TICKER_XYZ"],
    )
    assert entity_uuid in batch["0001045810"]
    assert "issuer:lei:549300S4KLFTLO7GSQ80" in batch["0001045810"]
    assert "issuer:cik:0001045810" in batch["0001045810"]
    assert batch["UNKNOWN_TICKER_XYZ"] == ("UNKNOWN_TICKER_XYZ",)


def test_query_rows_sets_mart_readonly_timeout_and_resets_role(monkeypatch: pytest.MonkeyPatch) -> None:
    from truealpha_runtime import issuer_modules_mart

    executed: list[tuple[str, Any]] = []
    connect_kwargs: list[dict[str, Any]] = []

    class _FakeCur:
        def __enter__(self) -> _FakeCur:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def execute(self, sql: str, params: Any = None) -> None:
            executed.append((sql, params))

        def fetchall(self) -> list[dict[str, Any]]:
            return [{"ok": 1}]

    class _FakeConn:
        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def cursor(self, **_k: Any) -> _FakeCur:
            return _FakeCur()

    def _fake_connect(_dsn: str, **kwargs: Any) -> _FakeConn:
        connect_kwargs.append(kwargs)
        return _FakeConn()

    monkeypatch.setattr(issuer_modules_mart.psycopg, "connect", _fake_connect)
    rows = issuer_modules_mart._query_rows("postgresql://unused", "select 1 as ok")
    assert rows == [{"ok": 1}]
    assert "autocommit" not in connect_kwargs[0]
    assert [sql for sql, _ in executed] == [
        "set local role mart_readonly",
        "select set_config('statement_timeout', '5s', true)",
        "select 1 as ok",
        "reset role",
    ]


def test_resolve_issuer_id_candidates_batch_propagates_db_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    from truealpha_runtime import issuer_modules_mart

    monkeypatch.setattr(
        issuer_modules_mart,
        "_query_rows",
        lambda *_a, **_k: (_ for _ in ()).throw(psycopg.OperationalError("down")),
    )
    with pytest.raises(psycopg.OperationalError, match="down"):
        issuer_modules_mart.resolve_issuer_id_candidates_batch("postgresql://unused", ["NVDA"])


def test_identity_match_and_candidate_expansion_include_listing_id_ticker() -> None:
    from truealpha_runtime.issuer_modules_mart import _IDENTITY_MATCH_SQL, _append_resolved_candidates

    assert "split_part(ei.listing_id, ':', 3)" in _IDENTITY_MATCH_SQL
    assert "lower(ei.listing_id) = lower(inp.q)" in _IDENTITY_MATCH_SQL
    target: list[str] = ["GOOGL"]
    _append_resolved_candidates(
        target,
        {
            "entity_id": "ffb3fc08-5a47-56e1-8a6f-a376c8087ed1",
            "legacy_id": "company:cik:1652044",
            "current_ticker": "GOOG",
            "cik": "0001652044",
            "lei": "5493006MHB84DD0ZWV18",
            "listing_id": "listing:xnas:googl",
        },
    )
    assert "listing:xnas:googl" in target
    assert "issuer:cik:0001652044" in target
    assert "ffb3fc08-5a47-56e1-8a6f-a376c8087ed1" in target
    target_asml: list[str] = ["0000937966"]
    _append_resolved_candidates(target_asml, {"listing_id": "listing:xnas:asml"})
    assert "ASML" in target_asml


def test_append_resolved_candidates_and_display_keys_emit_padded_and_unpadded_cik_forms() -> None:
    """Padded and unpadded numeric CIKs must resolve symmetrically (#2012)."""
    from truealpha_runtime.issuer_modules_mart import (
        _IDENTITY_MATCH_SQL,
        _append_resolved_candidates,
        _display_keys_for_row,
    )

    padded_targets: list[str] = []
    _append_resolved_candidates(
        padded_targets,
        {"entity_id": "e-1", "cik": "0000320193", "lei": "HWUPKR0MPOU8FGXBT394"},
    )
    for expected in (
        "0000320193",
        "320193",
        "issuer:cik:0000320193",
        "company:cik:0000320193",
        "company:cik:320193",
        "issuer:cik:320193",
        "issuer:lei:HWUPKR0MPOU8FGXBT394",
    ):
        assert expected in padded_targets

    unpadded_targets: list[str] = []
    _append_resolved_candidates(unpadded_targets, {"entity_id": "e-2", "cik": "320193"})
    for expected in (
        "0000320193",
        "320193",
        "issuer:cik:0000320193",
        "company:cik:0000320193",
        "company:cik:320193",
        "issuer:cik:320193",
    ):
        assert expected in unpadded_targets

    display_keys = _display_keys_for_row({"issuer_id": "e-1", "cik": "320193"})
    for expected in ("issuer:cik:0000320193", "company:cik:0000320193", "company:cik:320193", "issuer:cik:320193"):
        assert expected in display_keys
    assert "btrim(coalesce(ei.cik, '')) ~ '^[0-9]{1,10}$'" in _IDENTITY_MATCH_SQL
    assert "lpad(btrim(ei.cik), 10, '0')" in _IDENTITY_MATCH_SQL


def test_resolve_issuer_identity_bridges_split_cik_and_lei_rows_via_basic_info(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from truealpha_runtime import issuer_modules_mart

    cik_row = {
        "raw_q": "issuer:cik:0000019617",
        "entity_id": "ded21770-989c-5e92-9e15-e3dfac0e35a1",
        "legacy_id": "issuer:cik:0000019617",
        "current_ticker": None,
        "cik": "0000019617",
        "lei": None,
        "listing_id": None,
    }
    lei_row = {
        "raw_q": "d2efd84f-e4c7-5d78-83c7-73f4e74e3047",
        "entity_id": "d2efd84f-e4c7-5d78-83c7-73f4e74e3047",
        "legacy_id": "issuer:lei:8I5DZWZKVSZI1NUHU748",
        "current_ticker": "JPM",
        "cik": None,
        "lei": "8I5DZWZKVSZI1NUHU748",
        "listing_id": "listing:xnys:jpm",
    }
    bi_row = {
        "issuer_id": "d2efd84f-e4c7-5d78-83c7-73f4e74e3047",
        "cik": "0000019617",
        "primary_ticker": "JPM",
    }

    class _FakeCur:
        def __init__(self, *, fail_basic_info: bool = False) -> None:
            self._rows: list[dict[str, Any]] = []
            self.fail_basic_info = fail_basic_info
            self.sqls: list[str] = []

        def execute(self, sql: str, params: Any = None) -> None:
            self.sqls.append(sql)
            if sql.startswith(("savepoint", "release savepoint", "rollback to savepoint")):
                self._rows = []
                return
            if "from mart.issuer_profiles" in sql:
                if self.fail_basic_info:
                    raise psycopg.errors.UndefinedTable("missing view")
                self._rows = [bi_row]
                return
            queries = set(params[0]) if params else set()
            matched: list[dict[str, Any]] = []
            if "issuer:cik:0000019617" in queries:
                matched.append(cik_row)
            if "d2efd84f-e4c7-5d78-83c7-73f4e74e3047" in queries or "JPM" in queries:
                matched.append(lei_row)
            self._rows = matched

        def fetchall(self) -> list[dict[str, Any]]:
            return self._rows

    cands, legacy = issuer_modules_mart.resolve_issuer_identity_from_cursor(_FakeCur(), "issuer:cik:0000019617")
    assert "issuer:lei:8I5DZWZKVSZI1NUHU748" in cands
    assert "d2efd84f-e4c7-5d78-83c7-73f4e74e3047" in cands
    assert "JPM" in cands
    assert legacy["d2efd84f-e4c7-5d78-83c7-73f4e74e3047"] == "issuer:lei:8I5DZWZKVSZI1NUHU748"

    # Missing/inaccessible mart.issuer_profiles bridge rolls back its nested savepoint without breaking Pass 1
    degraded_cur = _FakeCur(fail_basic_info=True)
    fallback_cands, _ = issuer_modules_mart.resolve_issuer_identity_from_cursor(degraded_cur, "issuer:cik:0000019617")
    assert "ded21770-989c-5e92-9e15-e3dfac0e35a1" in fallback_cands
    assert "rollback to savepoint _issuer_bi_sp" in degraded_cur.sqls

    def _fake_query(_url: str, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if "from mart.issuer_profiles" in sql:
            return [bi_row]
        queries = set(params[0]) if params else set()
        out = []
        if "issuer:cik:0000019617" in queries:
            out.append(cik_row)
        if "d2efd84f-e4c7-5d78-83c7-73f4e74e3047" in queries or "JPM" in queries:
            out.append(lei_row)
        return out

    monkeypatch.setattr(issuer_modules_mart, "_query_rows", _fake_query)
    batch = issuer_modules_mart.resolve_issuer_id_candidates_batch("postgresql://unused", ["issuer:cik:0000019617"])
    assert "issuer:lei:8I5DZWZKVSZI1NUHU748" in batch["issuer:cik:0000019617"]
