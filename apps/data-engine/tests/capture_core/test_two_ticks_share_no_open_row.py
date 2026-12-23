"""A tick holds no row that a second tick writes too (#2154).

A tick runs in one transaction. Rows with a content-addressed or natural key can be the same in two
universes: an evidence node is `<kind>:<sha256 of the content>`, a `raw.fetches` row is
(source, record id, sha256 of the bytes). The first tick inserted them during its capture and held
them until it committed, about 35 minutes on Production, so the second tick waited on the key and
failed with `LockNotAvailable`.

Both ticks below are the real tick op of their universe, on their own connections. Only the
vendor routes are replaced. The second tick runs, with a short lock timeout, while the first one
is open: in its capture, after its materialization and before it registers its run.

Each test uses a database of its own, because a test commits and holds a second connection. It is
a clone of one database that holds the committed ticks of an earlier day.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from data_engine import db, raw_store
from data_engine.config import settings
from data_engine.contracts.datahub import CaptureWorkItem
from data_engine.contracts.obligation_reason_codes import ObligationReasonCode
from data_engine.datahub import quality_report
from data_engine.datahub.capture_core import composition
from data_engine.datahub.capture_core.concept_mapping import publish_governed_object
from data_engine.datahub.capture_core.executor import (
    Corroboration,
    FetchFailure,
    FetchOutcome,
    FetchSuccess,
    NormalizedRecord,
    RawResponse,
    build_corroboration,
)
from data_engine.datahub.capture_core.parser_identity import PARSER_VERSION
from data_engine.datahub.capture_core.source_registrations import (
    TWELVE_DATA_MAPPING_VERSION,
    TWELVE_DATA_ORIGIN,
    TWELVE_DATA_PARSER_VERSION,
)
from data_engine.lanes import capture as capture_lane
from data_engine.sources import gateway
from data_engine.sources.landed_keys import MemoryLandedKeys
from macro_seed import seed_observation
from psycopg.types.json import Jsonb
from truealpha_contracts.common import canonical_sha256
from truealpha_contracts.models import DataSource
from truealpha_contracts.universes import lane_name, record
from truealpha_runtime.testing import InMemoryRawObjectStore, clone_test_database, isolated_test_database

pytestmark = pytest.mark.deps

# The two ticks of Production that overlapped: qqq opens at 23:20, the canary at 23:47.
TODAY = date(2026, 12, 1)
QQQ_AT = datetime(2026, 12, 1, 23, 20, tzinfo=UTC)
CANARY_AT = datetime(2026, 12, 1, 23, 47, tzinfo=UTC)
# The days before: the committed state that today's ticks start from. Old enough not to be reused.
EARLIER = timedelta(days=7)

_CIKS = {
    "AAPL": 320193,
    "GOOGL": 1652044,
    "GOOG": 1652044,
    "ASML": 937966,
    "HBAN": 49196,
    "CINF": 20286,
    "MSFT": 789019,
}
MEMBERS = {
    "canary": ("AAPL", "GOOGL", "GOOG", "ASML", "HBAN", "CINF"),
    "qqq": ("AAPL", "GOOGL", "GOOG", "ASML", "MSFT"),
}
_FIELDS = ["issuer_id", "instrument_id", "listing_id", "ticker"]


def _publish_universe(connection: psycopg.Connection, key: str) -> None:
    instruments = [
        [f"issuer:cik:{_CIKS[t]:010d}", f"security:test:{t.lower()}", f"listing:xnas:{t.lower()}", t]
        for t in MEMBERS[key]
    ]
    denominator = {
        "universe_id": f"{record(key).id_prefix}2026-09-30",
        "report_date": "2026-09-30",
        "issuer_count": len({row[0] for row in instruments}),
        "instrument_count": len(instruments),
        "instrument_tuple_fields": _FIELDS,
        "instruments": instruments,
        "instrument_mapping_sha256": canonical_sha256({"fields": _FIELDS, "instruments": instruments}),
    }
    sha = canonical_sha256(denominator)
    publish_governed_object(
        connection,
        kind=lane_name(key),
        contract_id=f"universe-list:{sha}",
        content_sha256=sha,
        payload=Jsonb(denominator),
        note="test",
    )


class _Vendor:
    """Answers each cell like the real routes: the same bytes and record id for the same listing and day."""

    def __init__(self, plan: composition.PlannedRun, before_last: Callable[[], None], missing: str | None) -> None:
        self._plan = plan
        self._before_last = before_last
        self._missing = missing
        self._left = len(plan.work_items)

    def fetch(self, work_item: CaptureWorkItem) -> FetchOutcome:
        self._left -= 1
        if self._left == 0:
            self._before_last()
        binding = self._plan.bindings[work_item.work_item_id]
        semantic = binding.obligation.capture_requirement_id.removesuffix(":v1")
        issuer_id, instrument_id, listing_id, ticker = self._plan.coordinates[binding.obligation.subject.id]
        if ticker == self._missing and semantic == "financial-fact":
            return FetchFailure(ObligationReasonCode.FIELD_UNAVAILABLE)
        day = self._plan.cutoff.date()
        session = day - timedelta(days=1)
        payload: dict[str, Any] = {"issuer_id": issuer_id, "instrument_id": instrument_id, "listing_id": listing_id}
        if semantic == "market-price":
            payload |= {"currency": "USD", "close": str(100 + day.day)}
            source, record_id, known = DataSource.YAHOO, f"chart:{ticker}:{session.isoformat()}", day
        elif semantic == "financial-fact":
            payload |= {"operating_branch": "non_financial", "currency": "USD", "pre_provision_profit": None}
            payload |= dict.fromkeys(("gross_profit", "total_assets", "revenue", "shares_outstanding"), "1000000")
            payload |= {"headcount": "1000"}
            source, record_id, known = DataSource.SEC, f"companyfacts:CIK{_CIKS[ticker]:010d}", day
        else:
            payload |= {"ticker": ticker}
            source, record_id, known = DataSource.RELEASE, f"{semantic}:{listing_id}", date(2026, 9, 30)
        body = json.dumps({"semantic": semantic, "ticker": ticker, "payload": payload}, sort_keys=True).encode()
        return FetchSuccess(
            raw=RawResponse(body=body, source=source, record_id=record_id),
            normalized_sha256=canonical_sha256(payload),
            valid_from=known - timedelta(days=1),
            transaction_time=datetime.combine(known, datetime.min.time(), tzinfo=UTC) + timedelta(hours=21),
            confidence=Decimal("0.9"),
            record=NormalizedRecord(payload=payload, parser_version=PARSER_VERSION, mapping_version="test:v1"),
            corroborations=(_second_origin(ticker, payload, known),) if semantic == "market-price" else (),
        )


def _second_origin(ticker: str, payload: Mapping[str, Any], known: date) -> Corroboration:
    return build_corroboration(
        origin=TWELVE_DATA_ORIGIN,
        parser_version=TWELVE_DATA_PARSER_VERSION,
        mapping_version=TWELVE_DATA_MAPPING_VERSION,
        payload=payload,
        transaction_time=datetime.combine(known, datetime.min.time(), tzinfo=UTC) + timedelta(hours=21),
        confidence=Decimal("0.9"),
        raw_bytes=json.dumps({"ticker": ticker, "close": payload["close"]}, sort_keys=True).encode(),
        raw_source=DataSource.TWELVE_DATA,
        record_id=f"{TWELVE_DATA_ORIGIN}:{ticker}:{known.isoformat()}",
    )


class _Log:
    def info(self, _message: str) -> None: ...

    def warning(self, _message: str) -> None: ...


class _Context:
    log = _Log()

    def add_output_metadata(self, _metadata: Mapping[str, object]) -> None: ...


class _Ticks:
    def __init__(self, database: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.database = database
        self.monkeypatch = monkeypatch
        self.before_last_fetch: dict[str, Callable[[], None]] = {}
        self.missing: dict[str, str] = {}
        self.lock_timeout_ms = 30000
        monkeypatch.setattr(composition, "build_routes", self._routes)
        monkeypatch.setattr(db, "connect", self._connect)

    def _connect(self, *, autocommit: bool = False) -> psycopg.Connection:
        return psycopg.connect(self.database, options=f"-c lock_timeout={self.lock_timeout_ms}", autocommit=autocommit)

    def _routes(self, plan: composition.PlannedRun, _connection: object, **_kwargs: object) -> dict[str, _Vendor]:
        key = plan.source_label.split("-")[1]
        vendor = _Vendor(plan, self.before_last_fetch.pop(key, lambda: None), self.missing.get(key))
        return {item.work_item_id: vendor for item in plan.work_items}

    def run(self, key: str, at: datetime) -> str:
        config = capture_lane.LiveTickConfig(executed_at=at.isoformat())
        return capture_lane._run_tick(_Context(), config, capture_lane.universe_tick(key))  # type: ignore[arg-type]

    def second(self, outcome: list[str], at: datetime = CANARY_AT) -> Callable[[], None]:
        """Run the canary tick now, on a connection that does not wait."""

        def run() -> None:
            self.lock_timeout_ms = 1000
            try:
                outcome.append(self.run("canary", at))
            finally:
                self.lock_timeout_ms = 30000

        return run


def _use(patch: pytest.MonkeyPatch, database: str, store: InMemoryRawObjectStore) -> _Ticks:
    patch.setattr(settings, "database_url", database)
    patch.setattr(settings, "external_call_ledger", "off")
    patch.setattr(raw_store, "_store", store)
    return _Ticks(database, patch)


@pytest.fixture(scope="module")
def earlier_day() -> Iterator[tuple[str, InMemoryRawObjectStore]]:
    """A database with the universe heads and one committed tick of each universe."""
    store = InMemoryRawObjectStore()
    with isolated_test_database("twoticks") as url:
        # The per-test fixtures of conftest do not cover a module fixture, so it isolates the gateway itself.
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(gateway, "_writer", gateway.MemoryLedger())
            patch.setattr(gateway, "_landed_keys", MemoryLandedKeys())
            harness = _use(patch, url, store)
            with psycopg.connect(url) as connection:
                for key in MEMBERS:
                    _publish_universe(connection, key)
                seed_observation(connection, TODAY - EARLIER - timedelta(days=1))
                seed_observation(connection, TODAY - timedelta(days=1))
            harness.run("canary", CANARY_AT - EARLIER)
            harness.run("qqq", QQQ_AT - EARLIER)
        yield url, store


@pytest.fixture
def ticks(earlier_day: tuple[str, InMemoryRawObjectStore], monkeypatch: pytest.MonkeyPatch) -> Iterator[_Ticks]:
    database, store = earlier_day
    with clone_test_database(database, "twoticks") as clone:
        yield _use(monkeypatch, str(clone), store)


def _after(monkeypatch: pytest.MonkeyPatch, owner: object, name: str, hook: Callable[[], None]) -> None:
    """Run `hook` once, right before the next call of `owner.name`."""
    original = getattr(owner, name)

    def wrapped(*args: object, **kwargs: object) -> object:
        monkeypatch.setattr(owner, name, original)
        hook()
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, wrapped)


def _assert_evidence_complete(database: str, run_id: str) -> None:
    """Each primary observation of the run has its node, its raw node and the run in the graph."""
    with psycopg.connect(database) as connection:
        row = connection.execute(
            """
            with captured as (
                select distinct 'normalized-observation:' || o.normalized_payload_sha256 as observation,
                       'raw-fetch:' || f.payload_sha256 as raw
                from raw.capture_obligations obligation
                join staging.capture_normalized_observations o on o.capture_obligation_id = obligation.obligation_id
                join raw.capture_source_vintages v on v.source_vintage_id = o.source_vintage_id
                join raw.fetches f on f.id = v.raw_fetch_id
                where obligation.run_id = %(run)s and o.parser_version = %(primary)s
            )
            select count(*),
                   count(*) filter (where exists (
                       select 1 from staging.evidence_edges e where e.relation = 'derived_from'
                       and e.from_id = c.observation and e.to_id = c.raw)
                     and exists (
                       select 1 from staging.evidence_edges e where e.relation = 'member_of'
                       and e.from_id = c.raw and e.to_id = %(run)s))
            from captured c
            """,
            {"run": run_id, "primary": PARSER_VERSION},
        ).fetchone()
    assert row is not None
    assert row[0] > 0
    assert row[0] == row[1]


@pytest.mark.parametrize(
    "moment", ["capture", "capture, same cutoff", "capture, unregistered heads", "materialization", "run registration"]
)
def test_a_second_tick_completes_while_the_first_one_is_open(
    ticks: _Ticks, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    second: list[str] = []
    if moment == "capture":
        ticks.before_last_fetch["qqq"] = ticks.second(second)
    elif moment == "capture, same cutoff":
        # Then the two ticks also build the same `derived_from` edges.
        ticks.before_last_fetch["qqq"] = ticks.second(second, QQQ_AT)
    elif moment == "capture, unregistered heads":
        # The first tick after a deploy that adds a universe writes its `mart.served_artifact` row.
        with psycopg.connect(ticks.database) as connection:
            connection.execute("delete from mart.served_artifact")
        ticks.before_last_fetch["qqq"] = ticks.second(second)
    elif moment == "materialization":
        # The report of the capture reads stored objects, so it can take long.
        _after(monkeypatch, quality_report, "build_report", ticks.second(second))
    else:
        _after(monkeypatch, capture_lane, "register_run_evidence", ticks.second(second))

    first = ticks.run("qqq", QQQ_AT)

    assert len(second) == 1
    _assert_evidence_complete(ticks.database, first)
    _assert_evidence_complete(ticks.database, second[0])


def test_a_second_tick_completes_while_a_degraded_first_one_is_open(
    ticks: _Ticks, monkeypatch: pytest.MonkeyPatch
) -> None:
    second: list[str] = []
    ticks.missing["qqq"] = "MSFT"
    _after(monkeypatch, quality_report, "build_report", ticks.second(second))

    with pytest.raises(composition.CaptureNotPublishableError) as refused:
        ticks.run("qqq", QQQ_AT)

    assert len(second) == 1
    _assert_evidence_complete(ticks.database, refused.value.run_id)
    _assert_evidence_complete(ticks.database, second[0])


class _CaptureDied(RuntimeError):
    pass


def _count(database: str, table: str) -> int:
    with psycopg.connect(database) as connection:
        row = connection.execute(f"select count(*) from {table}").fetchone()  # noqa: S608
    assert row is not None
    return int(row[0])


def test_a_tick_that_dies_in_the_capture_leaves_no_graph_and_keeps_its_landed_bytes(ticks: _Ticks) -> None:
    tables = ("staging.evidence_nodes", "staging.evidence_edges", "raw.capture_source_vintages", "raw.fetches")
    before = {table: _count(ticks.database, table) for table in tables}

    def die() -> None:
        raise _CaptureDied

    ticks.before_last_fetch["qqq"] = die
    with pytest.raises(_CaptureDied):
        ticks.run("qqq", QQQ_AT)

    after = {table: _count(ticks.database, table) for table in tables}
    assert after["staging.evidence_nodes"] == before["staging.evidence_nodes"]
    assert after["staging.evidence_edges"] == before["staging.evidence_edges"]
    assert after["raw.capture_source_vintages"] == before["raw.capture_source_vintages"]
    assert after["raw.fetches"] > before["raw.fetches"]
