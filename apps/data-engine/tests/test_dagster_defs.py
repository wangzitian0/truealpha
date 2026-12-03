"""The deployable Dagster entrypoint (#27): the module infra2's Staging/Production
daemon + webserver load with `-m data_engine.dagster_defs`.

Import-time / definition-load assertions — no database, no network. Importing the
module and building its `Definitions` is exactly what `dagster -m` and CI collection
do, so this proves the deploy target loads hermetically, that the deployed job graph
carries NO fixture seeding (#429 invariant I2), and that the schedule carries #27's
idempotency semantics.

The op-body checks at the bottom keep that promise: they invoke `run_topt_live_tick`
directly with every collaborator faked, so the op's reporting surface (#536: which
service objective degraded or unchanged the governed pointer) is asserted without a database.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import dagster as dg
import psycopg
import pytest
from data_engine import dagster_defs
from data_engine.config import settings
from data_engine.dagster_defs import (
    LiveTickConfig,
    defs,
    run_topt_live_tick,
    topt_live_schedule,
)
from data_engine.datahub.a1_evidence import PointerRegistration, UnmetObjective
from data_engine.datahub.capture_core.composition import PipelineResult, live_version_for
from data_engine.datahub.fetch_key import FetchKey
from data_engine.lanes import LANE_MODULES, capture, lane_definitions
from data_engine.lanes.capture import tick_cron
from truealpha_contracts.environment_contract import UnknownUniverse, load_environment_contract
from truealpha_contracts.universes import lane_name

pytestmark = pytest.mark.smoke

sys.path.insert(0, str(Path(__file__).resolve().parent / "support"))
from macro_seed import stub_rate  # noqa: E402


def _key(source: str, endpoint: str) -> FetchKey:
    """The identity of a call that the test makes: the test names no resource of its own."""
    return FetchKey(source, endpoint, "symbol:TEST", "2026-10-27")


def test_defs_is_exactly_the_union_of_the_registered_lanes() -> None:
    """`dagster -m data_engine.dagster_defs` resolves `defs`; it must build with no
    database and be the exact union of what the registered lanes declare —
    and the fixture canary NOT part of it (#429 I2)."""
    assert isinstance(defs, dg.Definitions)
    lanes = lane_definitions()
    assert set(lanes) == set(LANE_MODULES)

    def names(definitions: dg.Definitions, attribute: str) -> set[str]:
        return {item.name for item in getattr(definitions, attribute) or ()}

    for attribute in ("jobs", "schedules", "sensors"):
        declared = set().union(*(names(lane, attribute) for lane in lanes.values()))
        assert names(defs, attribute) == declared, f"root {attribute} != union of lane {attribute}"
    assert names(defs, "jobs"), "the lanes declare no job at all"
    # Sensors target jobs from another lane (triggers -> capture); the merged
    # repository must resolve them, which only the repository build proves.
    defs.get_repository_def()


def test_every_lane_module_is_registered() -> None:
    """A module under data_engine/lanes that LANE_MODULES does not name would load
    nowhere: its jobs exist in the image and run never. Registration is one line,
    and this makes forgetting it red."""
    from pathlib import Path

    package = Path(capture.__file__).parent
    on_disk = {f"data_engine.lanes.{path.stem}" for path in package.glob("*.py") if path.stem != "__init__"}
    assert on_disk == set(LANE_MODULES), (
        f"lane modules on disk {sorted(on_disk)} != registered {sorted(LANE_MODULES)}; "
        "add the module to data_engine.lanes.LANE_MODULES or delete it"
    )


#: Definitions a lane module imports from another lane in order to target them
#: (a sensor's `jobs=`), and therefore does not own or list. Anything else a
#: module builds must be in its own `defs`.
IMPORTED_NOT_OWNED: dict[str, set[str]] = {"data_engine.lanes.triggers": {"jobs"}}


def test_every_definition_a_lane_module_declares_is_in_its_defs() -> None:
    """The other half of "no frozen list": a job, schedule or sensor built in a lane
    module but left out of that module's `defs` is deployed nowhere. Assert over the
    objects the module actually built, not over a list someone remembered to update."""
    kinds = {"jobs": dg.JobDefinition, "schedules": dg.ScheduleDefinition, "sensors": dg.SensorDefinition}
    for module_name, lane in lane_definitions().items():
        module = __import__(module_name, fromlist=["defs"])
        for attribute, kind in kinds.items():
            if attribute in IMPORTED_NOT_OWNED.get(module_name, set()):
                continue
            built = {value.name for value in vars(module).values() if isinstance(value, kind)}
            listed = {item.name for item in getattr(lane, attribute) or ()}
            missing = built - listed
            assert not missing, f"{module_name} builds {attribute} {sorted(missing)} but its defs omit them"


def test_schedule_is_enabled_hourly_with_tick_driven_identity() -> None:
    # ENABLED is deliberate (#27 appended acceptance: schedule running in Staging).
    assert topt_live_schedule.default_status == dg.DefaultScheduleStatus.RUNNING
    assert topt_live_schedule.cron_schedule == tick_cron("topt", settings.environment)

    # Same tick -> same run_key + executed_at (idempotent retry); distinct ticks ->
    # distinct run_key (two-cycle proof). No wall clock.
    tick = datetime(2026, 7, 20, 6, 15, 0, tzinfo=UTC)
    context = dg.build_schedule_context(scheduled_execution_time=tick)
    first = topt_live_schedule(context)
    second = topt_live_schedule(context)
    assert first.run_key == second.run_key == tick.isoformat()
    assert first.run_config["ops"]["run_topt_live_tick"]["config"]["executed_at"] == tick.isoformat()

    later = dg.build_schedule_context(scheduled_execution_time=datetime(2026, 7, 20, 7, 15, 0, tzinfo=UTC))
    assert topt_live_schedule(later).run_key != first.run_key


def test_no_schedule_ever_forces_a_fetch() -> None:
    """#874: forcing is an operator's decision. A scheduled tick keeps #635's reuse
    window, which is what protects the vendor budget across the night's three ticks."""
    tick = datetime(2026, 7, 20, 6, 15, 0, tzinfo=UTC)
    for declared in capture.TICKS:
        if declared.cron is None:
            continue
        schedule = defs.get_schedule_def(declared.schedule_name)
        request = schedule(dg.build_schedule_context(scheduled_execution_time=tick))
        config = request.run_config["ops"][declared.op_name]["config"]
        assert config.get("force_fetch", False) is False, declared.key
    assert LiveTickConfig(executed_at=tick.isoformat()).force_fetch is False


def test_live_version_is_tick_deterministic() -> None:
    tick = datetime(2026, 7, 20, 6, 15, 0, tzinfo=UTC)
    assert live_version_for(tick) == "live-20260720T0615"
    assert live_version_for(tick) == live_version_for(tick)  # retry-stable
    assert live_version_for(datetime(2026, 7, 20, 7, 15, 0, tzinfo=UTC)) != live_version_for(tick)


def test_packaged_corpus_matches_the_tests_fixture_byte_for_byte() -> None:
    # The deployed image has only site-packages, so the live pipeline reads the
    # corpus from package data. This pins the packaged copy to the canonical
    # tests fixture so the two can never drift.
    import hashlib
    from importlib import resources
    from pathlib import Path

    packaged = resources.files("data_engine.datahub.data").joinpath("corpus.v1.json").read_bytes()
    fixture = (
        Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "capture_control" / "corpus.v1.json"
    ).read_bytes()
    assert hashlib.sha256(packaged).hexdigest() == hashlib.sha256(fixture).hexdigest()


# -- the op's reporting surface (#536) --------------------------------------------------

TICK = "2026-07-30T22:15:00+00:00"
_QUALITY = {
    "available_count": 84,
    "requested_count": 84,
    "independent_reconciliation": "0.0000",
}


class _FakeConnection:
    """Stands in for the tick's psycopg connection: opened, committed, closed."""

    def __enter__(self):
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def commit(self) -> None:
        return None


def _fake_tick(monkeypatch, registration: PointerRegistration) -> None:
    """Fake every collaborator the op calls, so only the op's own reporting is under
    test. `register_run_evidence` returns the given verdict verbatim."""
    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: _FakeConnection())
    monkeypatch.setattr(capture, "ensure_served_head_artifacts", lambda *_a, **_k: 0)
    monkeypatch.setattr(
        capture,
        "run_capture_pipeline",
        lambda *args, **kwargs: PipelineResult(
            run_id="capture-run:" + "a" * 64,
            release_manifest_id="release-manifest:" + "b" * 64,
            core_result_count=20,
            quality_report_id="datahub-quality-report:" + "c" * 64,
            quality=dict(_QUALITY),
            risk_free_rate=stub_rate(),
        ),
    )
    monkeypatch.setattr(capture, "seed_strategy_inputs_from_capture", lambda *a, **k: 21)
    monkeypatch.setattr(capture, "count_complete_strategy_inputs", lambda *a, **k: (20, 20))
    monkeypatch.setattr(
        capture,
        "run_strategy_replay_for_cutoff",
        lambda *a, **k: ("strategy-run:" + "d" * 64, 20, "snapshot:" + "e" * 64),
    )
    monkeypatch.setattr(capture, "register_run_evidence", lambda *a, **k: registration)
    # #544: the plausibility gate reads mart through the connection; these tests fake the
    # connection, so the gate is stubbed to a passing verdict.
    from data_engine.datahub.capture_core.plausibility_gate import Verdict

    passing = Verdict("v4", (), ())
    monkeypatch.setattr(capture, "judge_issuers", lambda *a, **k: passing)
    monkeypatch.setattr(capture, "judge_strategy", lambda *a, **k: passing)
    # #1323: the tick also reads the issuers whose registry read failed, through the connection.
    monkeypatch.setattr(capture, "registry_unavailable_issuers", lambda *a, **k: [])
    # #1518: the tick also reads the issuers with several listings and no declared primary listing, through the
    # connection; these tests fake the connection, so none exists here.
    monkeypatch.setattr(capture, "undeclared_primary_listing_issuers", lambda *a, **k: ())


def _run_tick(monkeypatch, registration: PointerRegistration):
    _fake_tick(monkeypatch, registration)
    context = dg.build_op_context()
    run_topt_live_tick(context, LiveTickConfig(executed_at=TICK))
    return context.get_output_metadata("result")


def test_an_unadvanced_pointer_names_the_failing_objective_in_op_metadata(monkeypatch) -> None:
    # The failing objective is visible without reading the database.
    metadata = _run_tick(
        monkeypatch,
        PointerRegistration(
            run_id="capture-run:" + "a" * 64,
            sequence=9,
            unmet=(UnmetObjective(objective="corroborated_share", required="0.95", observed="0.2353"),),
            advanced=False,
        ),
    )

    assert metadata["pointer_advanced"] is False
    assert metadata["pointer_sequence"] == 9  # the incumbent head, untouched
    assert "corroborated_share" in metadata["unmet_service_objectives"]
    assert "required >= 0.95" in metadata["unmet_service_objectives"]
    assert "observed 0.2353" in metadata["unmet_service_objectives"]
    assert metadata["is_degraded"] is True


def test_a_degraded_pointer_advances_under_weak_gate(monkeypatch) -> None:
    metadata = _run_tick(
        monkeypatch,
        PointerRegistration(
            run_id="capture-run:" + "a" * 64,
            sequence=10,
            unmet=(UnmetObjective(objective="corroborated_share", required="0.95", observed="0.2353"),),
            advanced=True,
        ),
    )

    assert metadata["pointer_advanced"] is True
    assert metadata["pointer_sequence"] == 10
    assert metadata["is_degraded"] is True
    assert "corroborated_share" in metadata["unmet_service_objectives"]


def test_an_accepted_pointer_reports_the_advance_it_made(monkeypatch) -> None:
    metadata = _run_tick(
        monkeypatch,
        PointerRegistration(run_id="capture-run:" + "a" * 64, sequence=10, unmet=()),
    )

    assert metadata["pointer_advanced"] is True
    assert metadata["pointer_sequence"] == 10
    assert metadata["is_degraded"] is False
    assert metadata["unmet_service_objectives"] == "every objective met"


def test_the_strategy_replay_gets_the_rate_the_core_engine_used_and_the_op_reports_its_lineage(monkeypatch) -> None:
    """#1255: one tick reads one rate. The pipeline resolves it. The strategy replay takes it from the
    pipeline result. The op metadata names the day it was observed and the raw row behind it."""
    registration = PointerRegistration(run_id="capture-run:" + "a" * 64, sequence=11, unmet=())
    _fake_tick(monkeypatch, registration)
    rate = stub_rate("0.0431", observation_date=datetime(2026, 7, 29, tzinfo=UTC).date())
    monkeypatch.setattr(
        capture,
        "run_capture_pipeline",
        lambda *args, **kwargs: PipelineResult(
            run_id="capture-run:" + "a" * 64,
            release_manifest_id="release-manifest:" + "b" * 64,
            core_result_count=20,
            quality_report_id="datahub-quality-report:" + "c" * 64,
            quality=dict(_QUALITY),
            risk_free_rate=rate,
        ),
    )
    passed: dict[str, object] = {}

    def replay(*args, **kwargs):
        passed.update(kwargs)
        return "strategy-run:" + "d" * 64, 20, "snapshot:" + "e" * 64

    monkeypatch.setattr(capture, "run_strategy_replay_for_cutoff", replay)
    context = dg.build_op_context()

    run_topt_live_tick(context, LiveTickConfig(executed_at=TICK))

    assert passed["risk_free_rate"] == rate, "the replay gets the resolved rate of the pipeline, with its lineage"
    metadata = context.get_output_metadata("result")
    assert (
        metadata["risk_free_series_id"],
        metadata["risk_free_rate"],
        metadata["risk_free_observation_date"],
        metadata["risk_free_source"],
        metadata["risk_free_fetch_id"],
    ) == ("us_treasury_bill_3_month", "0.0431", "2026-07-29", "us-treasury", rate.fetch_id)


def _two_issuers_flagged(monkeypatch, flagged: list[str]) -> None:
    """The gate judged two issuers; the registry could not classify `flagged`."""
    from data_engine.datahub.capture_core.plausibility_gate import Verdict

    judged = Verdict("v4", (), (), issuers={"listing:a": "issuer:a", "listing:b": "issuer:b"})
    monkeypatch.setattr(capture, "judge_issuers", lambda *a, **k: judged)
    monkeypatch.setattr(capture, "registry_unavailable_issuers", lambda *a, **k: flagged)


def test_a_tick_without_a_strategy_refuses_a_run_in_which_the_registry_classified_no_issuer(monkeypatch) -> None:
    """#1323: the sentinel canary tick runs no strategy, so the empty eligible set cannot refuse it.
    When the registry classifies no issuer, every operating numerator is null; refuse the run."""
    _fake_tick(monkeypatch, PointerRegistration(run_id="capture-run:" + "a" * 64, sequence=3, unmet=()))
    _two_issuers_flagged(monkeypatch, ["issuer:a", "issuer:b"])

    with pytest.raises(dg.Failure, match="classified none of 2 issuers"):
        capture.run_canary_live_tick(dg.build_op_context(), LiveTickConfig(executed_at=TICK))


def test_a_tick_without_a_strategy_publishes_the_issuers_the_registry_classified(monkeypatch) -> None:
    _fake_tick(monkeypatch, PointerRegistration(run_id="capture-run:" + "a" * 64, sequence=3, unmet=()))
    _two_issuers_flagged(monkeypatch, ["issuer:a"])
    context = dg.build_op_context()

    capture.run_canary_live_tick(context, LiveTickConfig(executed_at=TICK))

    assert context.get_output_metadata("result")["registry_unavailable_excluded"] == ["issuer:a"]


def _logged_tick(monkeypatch, op, registration: PointerRegistration) -> tuple[list[str], dict]:
    """Run `op` with its info/warning lines recorded (Dagster's log manager does not
    reach caplog) and return (lines, output metadata)."""
    context = dg.build_op_context()
    lines: list[str] = []
    monkeypatch.setattr(context.log, "info", lambda message, *args, **kwargs: lines.append(message))
    monkeypatch.setattr(context.log, "warning", lambda message, *args, **kwargs: lines.append(message))
    op(context, LiveTickConfig(executed_at=TICK))
    return lines, context.get_output_metadata("result")


def test_lost_corroborations_reach_the_tick_summary(monkeypatch, caplog) -> None:
    """#885: the adapters' "a second origin never fails the primary" is kept, but a
    revoked key or a dead OpenD must be told apart from "the vendor had nothing". The
    capture runs the DEPLOYED market-price adapter with a second origin that raises on
    every cell; each loss is a warning, and the tick summary and op metadata carry the
    per-origin count that the tick bound around the capture."""
    import logging
    from datetime import date
    from decimal import Decimal

    from data_engine.contracts.datahub import CaptureWorkItem
    from data_engine.datahub.capture_core.executor import FetchSuccess
    from data_engine.datahub.capture_core.market_price_adapter import (
        CorroboratingOrigin,
        MarketPriceAdapter,
        MarketPriceQuote,
        MarketPriceTarget,
    )

    registration = PointerRegistration(run_id="capture-run:" + "a" * 64, sequence=11, unmet=())
    _fake_tick(monkeypatch, registration)

    def revoked(symbol: str, cutoff: date) -> MarketPriceQuote:
        raise PermissionError("twelve data key revoked")

    quote = MarketPriceQuote(
        raw_bytes=b"bar",
        close=Decimal("150.25"),
        as_of=date(2026, 7, 30),
        knowable_at=datetime(2026, 7, 30, tzinfo=UTC),
    )
    items = [
        CaptureWorkItem(
            campaign_id="capture-campaign:" + "1" * 64,
            source_request_id="source-request:" + digit * 64,
            schedule_policy_id="schedule-policy:" + "2" * 64,
        )
        for digit in ("3", "4")
    ]
    adapter = MarketPriceAdapter(
        {
            item.work_item_id: MarketPriceTarget(
                symbol, date(2026, 7, 30), "issuer:x", "security:y", f"listing:{symbol}"
            )
            for item, symbol in zip(items, ("AAPL", "MSFT"), strict=True)
        },
        lambda symbol, cutoff: quote,
        corroborating_origins=(
            CorroboratingOrigin(
                origin="twelve-data",
                parser_version="twelve-data-parser:v3",
                mapping_version="twelve-data-map:v3",
                value_key="close",
                confidence=Decimal("0.85"),
                fetch=revoked,
            ),
        ),
    )
    pipeline = PipelineResult(
        run_id="capture-run:" + "a" * 64,
        release_manifest_id="release-manifest:" + "b" * 64,
        core_result_count=20,
        quality_report_id="datahub-quality-report:" + "c" * 64,
        quality=dict(_QUALITY),
        risk_free_rate=stub_rate(),
    )

    def capture_through_the_adapter(*args, **kwargs) -> PipelineResult:
        for item in items:
            assert isinstance(adapter.fetch(item), FetchSuccess), "the primary capture must not fail"
        return pipeline

    monkeypatch.setattr(capture, "run_capture_pipeline", capture_through_the_adapter)
    with caplog.at_level(logging.WARNING):
        lines, metadata = _logged_tick(monkeypatch, run_topt_live_tick, registration)

    [summary] = [line for line in lines if line.startswith(f"topt live tick {TICK}: capture ")]
    assert (
        "; corroborations refused 2 (twelve-data fetch 2); capacity refused 0; served by failover 0; pointer sequence 11"
        in summary
    )
    assert metadata["corroborations_refused"] == 2
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 2 and all("twelve-data" in w and "PermissionError" in w for w in warnings)


def test_a_tick_that_lost_nothing_says_so(monkeypatch) -> None:
    """The canary's summary shape (`… (available x/y)`) carries the count too, and a tick
    whose origins all answered reports zero rather than omitting the figure."""
    from data_engine.lanes.capture import run_canary_live_tick

    registration = PointerRegistration(run_id="capture-run:" + "a" * 64, sequence=3, unmet=())
    _fake_tick(monkeypatch, registration)
    lines, metadata = _logged_tick(monkeypatch, run_canary_live_tick, registration)
    assert lines[-1] == (
        f"canary tick {TICK}: capture capture-run:{'a' * 64} (available 84/84); "
        "corroborations refused 0; capacity refused 0; served by failover 0; pointer sequence 3"
    )
    assert metadata["corroborations_refused"] == 0
    assert (metadata["capacity_refused"], metadata["budget_exhausted"]) == (0, 0)
    assert metadata["served_by_failover"] == 0


def test_a_tick_names_the_cells_served_by_failover(monkeypatch) -> None:
    """#862: a primary outage no longer empties cells, so it must not vanish either — the
    quality report's count of failover-served cells reaches the tick's summary line and
    its op metadata."""
    registration = PointerRegistration(run_id="capture-run:" + "a" * 64, sequence=4, unmet=())
    _fake_tick(monkeypatch, registration)
    monkeypatch.setattr(
        capture,
        "run_capture_pipeline",
        lambda *args, **kwargs: PipelineResult(
            run_id="capture-run:" + "a" * 64,
            release_manifest_id="release-manifest:" + "b" * 64,
            core_result_count=20,
            quality_report_id="datahub-quality-report:" + "c" * 64,
            quality={**_QUALITY, "served_by_failover_count": 2},
            risk_free_rate=stub_rate(),
        ),
    )
    lines, metadata = _logged_tick(monkeypatch, run_topt_live_tick, registration)
    [summary] = [line for line in lines if line.startswith(f"topt live tick {TICK}: capture ")]
    assert "; corroborations refused 0; capacity refused 0; served by failover 2; pointer sequence 4" in summary
    assert metadata["served_by_failover"] == 2


def _spent_today(call_ledger, source: str, count: int) -> None:
    from data_engine.sources import gateway

    now = datetime.now(UTC)
    # Today, and (except in the first minutes after midnight) outside every rate window;
    # the gate checks the budget before it queues, so the exception is harmless.
    at = max(now - timedelta(minutes=5), datetime.combine(now.date(), datetime.min.time(), tzinfo=UTC))
    call_ledger.extend(
        [gateway.CallRecord(source=source, endpoint="x", caller="earlier", called_at=at, ok=True)] * count
    )


def test_an_exhausted_budget_is_named_by_the_deployed_tick(monkeypatch, call_ledger) -> None:
    """Rule 6 through the deployed entry point (#729): the tick binds the capacity gate, so
    with production's 480-credit share of the shared Twelve Data key spent, the REAL
    Twelve Data fetcher is refused before it reaches the vendor — the cell stays
    single-origin with the loss at the `budget` stage — and a full Yahoo rate window defers
    the primary cell. The tick summary and op metadata name both. Red against a tick
    that only records: the fake vendor below fails any request that gets through."""
    import time
    from datetime import date

    from data_engine.config import settings
    from data_engine.contracts.datahub import CaptureWorkItem
    from data_engine.contracts.obligation_reason_codes import ObligationReasonCode
    from data_engine.datahub.capture_core import twelve_data_origin
    from data_engine.datahub.capture_core.executor import FetchFailure, FetchSuccess
    from data_engine.datahub.capture_core.market_price_adapter import (
        MarketPriceAdapter,
        MarketPriceQuote,
        MarketPriceTarget,
        yahoo_quote_fetcher,
    )
    from data_engine.sources import gateway, yahoo

    # The tier of `settings` is cached for the session, so the test names the environment of the gate itself.
    monkeypatch.setattr(gateway, "capacity_environment", lambda: "production")
    monkeypatch.setattr(settings, "twelve_data_api_key", "k")
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    registration = PointerRegistration(run_id="capture-run:" + "a" * 64, sequence=12, unmet=())
    _fake_tick(monkeypatch, registration)

    def no_request(*args, **kwargs):
        raise AssertionError("a refused request reached the vendor")

    class NoRequestClient:
        def __init__(self, **_kwargs: object) -> None: ...

        def __enter__(self):
            return self

        def __exit__(self, *_exc: object) -> None: ...

        get = staticmethod(no_request)
        request = staticmethod(no_request)

    monkeypatch.setattr(twelve_data_origin.httpx, "Client", NoRequestClient)
    monkeypatch.setattr(yahoo.httpx, "Client", NoRequestClient)
    _spent_today(call_ledger, "twelvedata", 480)
    real_scope = gateway.capacity_scope
    # The tick binds its own gate. This one refuses a call that has to wait, so the test never sleeps.
    monkeypatch.setattr(
        gateway, "capacity_scope", lambda given=None: real_scope(given or gateway.CapacityGate(max_wait_seconds=0.0))
    )
    origin = twelve_data_origin.twelve_data_origin()
    assert origin is not None
    items = [
        CaptureWorkItem(
            campaign_id="capture-campaign:" + "1" * 64,
            source_request_id="source-request:" + digit * 64,
            schedule_policy_id="schedule-policy:" + "2" * 64,
        )
        for digit in ("3", "4")
    ]
    target = MarketPriceTarget("AAPL", date(2026, 7, 30), "issuer:x", "security:y", "listing:aapl")
    quote = MarketPriceQuote(b"bar", Decimal("150.25"), date(2026, 7, 30), datetime(2026, 7, 30, tzinfo=UTC))
    corroborated = MarketPriceAdapter(
        {items[0].work_item_id: target}, lambda s, c: quote, corroborating_origins=(origin,)
    )
    deployed_primary = MarketPriceAdapter({items[1].work_item_id: target}, yahoo_quote_fetcher)
    outcomes: list = []

    def capture_under_the_gate(*args, **kwargs) -> PipelineResult:
        outcomes.append(corroborated.fetch(items[0]))
        # Production's Yahoo pace is 2 a second. Rows stamped a moment ahead keep the window full however slow the host is.
        ahead = datetime.now(UTC) + timedelta(seconds=5)
        call_ledger.extend(
            [gateway.CallRecord(source="yahoo", endpoint="x", caller="earlier", called_at=ahead, ok=True)] * 2
        )
        outcomes.append(deployed_primary.fetch(items[1]))
        return PipelineResult(
            run_id="capture-run:" + "a" * 64,
            release_manifest_id="release-manifest:" + "b" * 64,
            core_result_count=20,
            quality_report_id="datahub-quality-report:" + "c" * 64,
            quality=dict(_QUALITY),
            risk_free_rate=stub_rate(),
        )

    monkeypatch.setattr(capture, "run_capture_pipeline", capture_under_the_gate)
    lines, metadata = _logged_tick(monkeypatch, run_topt_live_tick, registration)

    single_origin, deferred = outcomes
    assert isinstance(single_origin, FetchSuccess) and single_origin.corroborations == ()
    assert isinstance(deferred, FetchFailure) and deferred.reason_code is ObligationReasonCode.DEFERRED_CAPACITY
    [summary] = [line for line in lines if line.startswith(f"topt live tick {TICK}: capture ")]
    assert (
        "; corroborations refused 1 (twelve-data budget 1); capacity refused 2 (twelvedata budget 1, yahoo capacity 1);"
        in summary
    )
    assert (metadata["budget_exhausted"], metadata["capacity_refused"]) == (1, 2)


def test_a_failed_tick_still_says_what_the_gate_refused(monkeypatch, call_ledger) -> None:
    """A capture refused for its shortfall (#538) raises before the summary line; the run
    log must still name the budget that caused it."""
    import pytest
    from data_engine.sources import gateway

    monkeypatch.setattr(gateway, "capacity_environment", lambda: "staging")
    _fake_tick(monkeypatch, PointerRegistration(run_id="capture-run:" + "a" * 64, sequence=1, unmet=()))
    _spent_today(call_ledger, "twelvedata", 320)  # staging's share of the 800 a day

    def refused_capture(*args, **kwargs):
        with gateway.record_call("twelvedata", "eod", caller="test", identity=_key("twelvedata", "eod")):
            raise AssertionError("a refused request ran")

    monkeypatch.setattr(capture, "run_capture_pipeline", refused_capture)
    context = dg.build_op_context()
    lines: list[str] = []
    monkeypatch.setattr(context.log, "warning", lambda message, *args, **kwargs: lines.append(message))
    with pytest.raises(gateway.BudgetExhausted):
        run_topt_live_tick(context, LiveTickConfig(executed_at=TICK))
    assert lines == [
        f"topt live tick {TICK} failed; corroborations refused 0; capacity refused 1 (twelvedata budget 1)"
    ]


def test_the_two_environments_never_tick_at_the_same_instant() -> None:
    """One shared Twelve Data key, an 8-requests-per-MINUTE ceiling, two environments:
    same-instant crons put ~15 req/min on it and each env lost ~6 of 21 second-origin
    cells every scheduled tick (2026-08-15/16: both envs 15/21 agreed, the governed
    head frozen three days). No single-environment test could see this — the collision
    is a cross-environment property, so the guard asserts the SCHEDULING, not a fetch.
    """
    production = tick_cron("topt", "production")
    staging = tick_cron("topt", "staging")
    assert production != staging, "same-instant crons re-create the per-minute collision"
    # Both stay in the settled after-close window the schedule's rationale requires.
    for cron in (production, staging):
        minute, hour, dom, month, dow = cron.split()
        assert (hour, dom, month, dow) == ("22", "*", "*", "*")
        assert 0 <= int(minute) <= 59
    # The full half-hour the fix promises: one env's ~6-minute request train plus
    # throttling drift must never reach the other's window.
    assert abs(int(production.split()[0]) - int(staging.split()[0])) >= 30
    # Alias safety: ENVIRONMENT=prod is production, not an accidental staging slot.
    assert tick_cron("topt", "prod") == production
    assert tick_cron("topt", "PRODUCTION") == production
    assert tick_cron("topt", "dev") == staging, "unrecognized envs share the lower-stakes slot"


def test_changing_topt_cron_in_variant_changes_topt_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    """Changing TOPT cron in a variant record alters the generated schedule (#1522 step 4)."""
    from truealpha_contracts import universes

    real_record = universes.record
    original = real_record("topt")
    variant = original.model_copy(update={"cron": {"production": "42 11 * * *", "staging": "15 22 * * *"}})
    monkeypatch.setattr(universes, "record", lambda k: variant if k == "topt" else real_record(k))
    monkeypatch.setattr(capture, "record", lambda k: variant if k == "topt" else real_record(k))
    defs_prod = capture.build_definitions("production")
    schedule = defs_prod.get_schedule_def("topt_live_schedule")
    assert schedule.cron_schedule == "42 11 * * *"


# -- #72 scope 4: ticks are declarations; the factory builds what they say -------------------


def test_every_declared_tick_is_deployed_under_its_own_names_and_is_a_trigger_target() -> None:
    """A universe is one entry in `capture.TICKS`. Each entry must reach the deployed
    root as a job whose only op carries the declared op name (operators launch by it,
    the sensor dispatches by it), and the manual-trigger sensor must target it."""
    from data_engine.lanes import triggers

    sensor_targets = {job.name for job in triggers.pipeline_trigger_sensor.jobs}
    for tick in capture.TICKS:
        job = defs.get_job_def(tick.job_name)
        assert {node.name for node in job.graph.node_defs} == {tick.op_name}, tick.key
        assert tick.job_name in sensor_targets, f"{tick.key} is not a manual-trigger target"
    scheduled = [tick for tick in capture.TICKS if tick.cron is not None]
    assert scheduled
    for tick in scheduled:
        schedule = defs.get_schedule_def(tick.schedule_name)
        assert schedule.cron_schedule == tick.cron and schedule.job.name == tick.job_name
    assert capture.TICK_BY_JOB == {tick.job_name: tick for tick in capture.TICKS}


# -- #874: a manual tick can force a fresh vendor fetch -----------------------------------------


def _capturing_tick(monkeypatch, calls: list[dict]) -> None:
    """`_fake_tick`, except the pipeline records the keywords the op called it with and
    reports back the forcing it was asked for, the way the real one does."""
    _fake_tick(monkeypatch, PointerRegistration(run_id="capture-run:" + "a" * 64, sequence=10, unmet=()))

    def pipeline(*args, **kwargs):
        calls.append(kwargs)
        return PipelineResult(
            run_id="capture-run:" + "a" * 64,
            release_manifest_id="release-manifest:" + "b" * 64,
            core_result_count=20,
            quality_report_id="datahub-quality-report:" + "c" * 64,
            quality=dict(_QUALITY),
            risk_free_rate=stub_rate(),
            forced_fetch=kwargs.get("force_fetch", False),
        )

    monkeypatch.setattr(capture, "run_capture_pipeline", pipeline)


def test_a_forced_launch_reaches_the_pipeline_and_says_so_in_op_metadata(monkeypatch) -> None:
    """Through the deployed op, not the pipeline function: the config an operator
    launches with (GraphQL or the admin trigger) must arrive at `run_capture_pipeline`."""
    calls: list[dict] = []
    _capturing_tick(monkeypatch, calls)

    forced = dg.build_op_context()
    run_topt_live_tick(forced, LiveTickConfig(executed_at=TICK, force_fetch=True))
    ordinary = dg.build_op_context()
    run_topt_live_tick(ordinary, LiveTickConfig(executed_at=TICK))

    assert [call["force_fetch"] for call in calls] == [True, False]
    # One tick time, one version handed down; the pipeline owns the forced identity.
    assert calls[0]["version"] == calls[1]["version"] == live_version_for(datetime.fromisoformat(TICK))
    assert forced.get_output_metadata("result")["forced_fetch"] is True
    assert ordinary.get_output_metadata("result")["forced_fetch"] is False


def test_the_strategy_history_job_and_schedule_are_deployed_and_follow_the_tick() -> None:
    """#1139: the projector runs from the deployed root, and its cutoffs come from the tick.

    The schedule passes the tick as `executed_at`. The op derives the monthly cutoffs from it.
    A wall-clock read in the lane would make a replay of the same tick build different cutoffs."""
    from data_engine.lanes import strategy_history as lane

    assert "data_engine.lanes.strategy_history" in LANE_MODULES
    assert lane.STRATEGY_HISTORY_JOB_NAME in {job.name for job in defs.jobs or ()}
    assert lane.strategy_history_schedule.name in {schedule.name for schedule in defs.schedules or ()}
    assert lane.strategy_history_schedule.cron_schedule == lane.STRATEGY_HISTORY_CRON

    tick = datetime(2026, 10, 13, 20, 7, tzinfo=UTC)
    request = lane.strategy_history_schedule(dg.build_schedule_context(scheduled_execution_time=tick))
    assert request.run_key == tick.isoformat()
    config = request.run_config["ops"]["project_strategy_history_op"]["config"]
    assert config["executed_at"] == tick.isoformat()
    assert dg.validate_run_config(lane.strategy_history_pipeline_job, request.run_config)


# -- #67 / #1281: multi-universe and staggered standards plane schedules ----------------------


def test_all_active_universes_and_standards_planes_are_scheduled_and_enabled_in_production() -> None:
    """#67 A1/A2: `defs` registers non-overlapping staggered UTC schedules for `topt`, `qqq`, `sp500`,
    `canary`, and the 4 Standards Plane schedules (`nport_monthly_schedule`, `13f_quarterly_schedule`,
    `form4_daily_schedule`, `10k_annual_schedule`). `topt`, `qqq`, and `canary` are RUNNING in
    production/prod; the SP500 schedules (#1310) and the 4 unimplemented per-form Standards Plane
    schedules stay registered and STOPPED until their budgets and per-form filters exist."""
    from data_engine.datahub.capture_core.universe_plane import UNIVERSE_SOURCES
    from data_engine.datahub.confidence_report import _universe_source
    from data_engine.lanes import standards, universe_refresh

    active_universe_keys = {"topt", "qqq", "sp500", "canary"}
    # #1310 / #67: the SP500 tick and constituent refresh stay registered and STOPPED until #206 /
    # a Twelve Data budget and valid constituent endpoint exist; the 4 staggered Standards Plane
    # schedules stay STOPPED until per-form standard implementations exist in ALL_STANDARDS.
    stopped_keys = {"sp500"}
    stopped_schedule_names = {
        "sp500_live_schedule",
        "sp500_universe_refresh_schedule",
        "nport_monthly_schedule",
        "13f_quarterly_schedule",
        "form4_daily_schedule",
        "10k_annual_schedule",
    }
    declared_tick_keys = {tick.key for tick in capture.TICKS}
    assert active_universe_keys == declared_tick_keys
    assert not hasattr(capture, "ALL_TICKS")
    assert not hasattr(universe_refresh, "active_universe_sources")
    assert not hasattr(standards, "extended_defs")

    assert {"qqq", "sp500", "canary"} == set(UNIVERSE_SOURCES)
    assert lane_name(UNIVERSE_SOURCES["sp500"].etf) == "universe-list:sp500"
    assert _universe_source("universe-list:sp500") == UNIVERSE_SOURCES["sp500"]

    for env in ("production", "prod", " PRODUCTION "):
        prod_defs = dagster_defs.build_definitions(env)
        for key in active_universe_keys:
            assert capture.is_universe_scheduled(key, env) is (key not in stopped_keys), (key, env)

        expected_schedules = {
            "topt_live_schedule": "15 22 * * *",
            "qqq_live_schedule": "20 23 * * *",
            "sp500_live_schedule": "15 1 * * *",
            "sp500_universe_refresh_schedule": universe_refresh.SP500_UNIVERSE_REFRESH_CRON,
            "canary_daily_schedule": "47 23 * * *",
            "nport_monthly_schedule": standards.NPORT_MONTHLY_CRON,
            "13f_quarterly_schedule": standards.THIRTEENF_QUARTERLY_CRON,
            "form4_daily_schedule": standards.FORM4_DAILY_CRON,
            "10k_annual_schedule": standards.TENK_ANNUAL_CRON,
        }
        seen_crons: dict[str, str] = {}
        for schedule_name, expected_cron in expected_schedules.items():
            schedule = prod_defs.get_schedule_def(schedule_name)
            expected_status = (
                dg.DefaultScheduleStatus.STOPPED
                if schedule_name in stopped_schedule_names
                else dg.DefaultScheduleStatus.RUNNING
            )
            assert schedule.default_status == expected_status, (schedule_name, env)
            assert schedule.execution_timezone == "UTC", schedule_name
            assert isinstance(schedule.cron_schedule, str)
            if schedule_name != "topt_live_schedule":
                assert schedule.cron_schedule == expected_cron, schedule_name
            assert schedule.cron_schedule not in seen_crons, (
                f"{schedule_name} collides on cron {schedule.cron_schedule!r} with {seen_crons[schedule.cron_schedule]}"
            )
            seen_crons[schedule.cron_schedule] = schedule_name

        # Check all (hour, minute) pairs across the 9 schedules are distinct so no two fire at the same UTC minute.
        hour_minute_slots: dict[tuple[int, int], str] = {}
        for schedule_name in expected_schedules:
            schedule = prod_defs.get_schedule_def(schedule_name)
            minute_str, hour_str = str(schedule.cron_schedule).split()[:2]
            slot = (int(hour_str), int(minute_str))
            assert slot not in hour_minute_slots, (
                f"{schedule_name} shares UTC (hour, minute) {slot} with {hour_minute_slots[slot]}"
            )
            hour_minute_slots[slot] = schedule_name

    # Outside production, QQQ and S&P 500 run in staging under #1651/#1661 while standards-plane backfills stay STOPPED.
    staging_defs = dagster_defs.build_definitions("staging")
    assert capture.is_universe_scheduled("qqq", "staging") is True
    assert capture.is_universe_scheduled("sp500", "staging") is True
    for running_in_staging in (
        "qqq_live_schedule",
        "qqq_price_refresh_schedule",
        "sp500_live_schedule",
        "sp500_universe_refresh_schedule",
    ):
        assert staging_defs.get_schedule_def(running_in_staging).default_status == dg.DefaultScheduleStatus.RUNNING
    for prod_only_name in (
        "nport_monthly_schedule",
        "13f_quarterly_schedule",
        "form4_daily_schedule",
        "10k_annual_schedule",
    ):
        assert staging_defs.get_schedule_def(prod_only_name).default_status == dg.DefaultScheduleStatus.STOPPED


def test_sp500_and_standards_plane_schedules_yield_valid_run_requests(monkeypatch) -> None:
    """Every newly registered schedule builds valid RunRequests and the SP500 tick op invokes
    `run_capture_pipeline` read-only with its existing signature."""
    tick = datetime(2026, 10, 15, 1, 15, tzinfo=UTC)
    context = dg.build_schedule_context(scheduled_execution_time=tick)

    sp500_req = dagster_defs.sp500_live_schedule(context)
    assert sp500_req.run_key == tick.isoformat()
    assert sp500_req.run_config["ops"]["run_sp500_live_tick"]["config"] == {
        "executed_at": tick.isoformat(),
        "force_fetch": False,
    }
    assert dg.validate_run_config(dagster_defs.sp500_live_pipeline_job, sp500_req.run_config)

    refresh_req = dagster_defs.sp500_universe_refresh_schedule(context)
    assert refresh_req.run_key == f"sp500:{tick.isoformat()}"

    assert dagster_defs.nport_monthly_schedule.job.name == "universe_refresh_pipeline"
    for schedule in (
        dagster_defs.thirteenf_quarterly_schedule,
        dagster_defs.form4_daily_schedule,
        dagster_defs.tenk_annual_schedule,
    ):
        assert schedule.job.name == "standard_backfill_pipeline", schedule.name

    for schedule in (
        dagster_defs.nport_monthly_schedule,
        dagster_defs.thirteenf_quarterly_schedule,
        dagster_defs.form4_daily_schedule,
        dagster_defs.tenk_annual_schedule,
    ):
        requests = list(schedule.evaluate_tick(context).run_requests)
        assert requests, schedule.name
        for req in requests:
            assert req.run_key and schedule.name in req.run_key

    calls: list[dict] = []
    _capturing_tick(monkeypatch, calls)
    op_ctx = dg.build_op_context()
    dagster_defs.run_sp500_live_tick(op_ctx, LiveTickConfig(executed_at=TICK))
    assert len(calls) == 1
    assert calls[0]["universe_head_kind"] == "universe-list:sp500"
    assert calls[0]["label_prefix"] == "production-sp500"
    assert calls[0]["force_fetch"] is False


def test_refresh_universes_skips_stopped_sp500_and_isolates_per_universe_transactions(monkeypatch) -> None:
    """While the contract lists `sp500` as stopped, `_refresh_universes` skips `sp500` (both constituent
    refresh and `IVV` N-PORT capture) and gives each active universe its own connection so one
    constituent failure never rolls back another universe's published list."""
    import psycopg
    from data_engine.config import settings
    from data_engine.datahub.capture_core import holdings_enrichment, nport_holdings
    from data_engine.datahub.capture_core.universe_plane import UNIVERSE_SOURCES, latest_quarter_end
    from data_engine.lanes import universe_refresh

    monkeypatch.setattr(settings, "environment", "production")
    commits: list[int] = []
    conn_counter = 0

    class _FakeConn:
        def __init__(self, cid: int) -> None:
            self.cid = cid

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def commit(self) -> None:
            commits.append(self.cid)

    def fake_connect(_dsn: str, **_options: object):
        nonlocal conn_counter
        conn_counter += 1
        return _FakeConn(conn_counter)

    monkeypatch.setattr(psycopg, "connect", fake_connect)
    nport_calls: list[str] = []
    monkeypatch.setattr(
        nport_holdings, "capture_fund_holdings", lambda conn, ticker: nport_calls.append(ticker) or f"ok:{ticker}"
    )
    monkeypatch.setattr(holdings_enrichment, "enrich_holding_identities", lambda conn, api_key="": "enriched")
    from truealpha_runtime import mart_refresh

    mv_refresh_calls: list[tuple[tuple[str, ...], bool, bool]] = []
    monkeypatch.setattr(
        mart_refresh,
        "refresh_mart_materialized_views",
        lambda conn, views=mart_refresh.MART_MV_REFRESH_ORDER, *, concurrently=True, commit_before=False: (
            mv_refresh_calls.append((tuple(views), concurrently, commit_before)) or tuple(views)
        ),
    )

    refreshed: list[str] = []

    def fake_refresh_and_publish(conn, source, *, report_date, note, openfigi_api_key=""):
        refreshed.append(source.etf)
        if source.etf == "qqq":
            raise ValueError("simulated qqq endpoint failure")
        return f"published:{source.etf}:{report_date}"

    ctx = dg.build_op_context()
    with pytest.raises(RuntimeError, match=r"^Universe refresh failed for: constituents:qqq$"):
        universe_refresh._refresh_universes(ctx, UNIVERSE_SOURCES, latest_quarter_end, fake_refresh_and_publish)

    # SP500 was skipped completely while STOPPED; canary still refreshed and committed despite qqq failing.
    assert refreshed == ["qqq", "canary"]
    assert nport_calls == ["QQQ"]
    assert len(commits) == 4  # canary constituents + QQQ N-PORT + identity enrichment + mart MV refresh
    assert mv_refresh_calls == [(mart_refresh.MART_MV_REFRESH_ORDER, True, True)]

    # In staging under #1651/#1661, qqq and sp500 are both scheduled so constituents and N-PORT capture run.
    refreshed.clear()
    nport_calls.clear()
    commits.clear()
    mv_refresh_calls.clear()
    monkeypatch.setattr(settings, "environment", "staging")
    universe_refresh._refresh_universes(
        ctx,
        UNIVERSE_SOURCES,
        latest_quarter_end,
        lambda conn, source, *, report_date, note, openfigi_api_key="": (
            refreshed.append(source.etf) or f"published:{source.etf}:{report_date}"
        ),
    )
    assert refreshed == ["qqq", "sp500", "canary"]
    assert nport_calls == ["QQQ", "IVV"]
    assert len(commits) == 7  # 3 constituents + 2 N-PORT + identity enrichment + mart MV refresh
    assert mv_refresh_calls == [(mart_refresh.MART_MV_REFRESH_ORDER, True, True)]


# -- #1310: the SP500 schedule stays STOPPED while its status in the contract is stopped ------------------

#: Every failure below shows this text, so a person who flips the SP500 status reads the reason first.
SP500_STOPPED_BECAUSE = (
    "environment_contract.v1.json holds the SP500 as stopped in production. The status is the only gate: "
    "no unlock, no verdict and no count of nights holds the tick back (owner decision D5 of 2026-10-26). "
    "#1310: one SP500 tick needs about 1,000 Twelve Data credits, and production owns 480 credits a day."
)


def _schedule_rows(definitions: dg.Definitions) -> dict[str, tuple[str, str]]:
    """Schedule name -> (job name, default status name) for each schedule in `definitions`."""
    return {
        schedule.name: (schedule.job_name, schedule.default_status.name) for schedule in definitions.schedules or ()
    }


def _running_sp500_schedules(rows: dict[str, tuple[str, str]]) -> list[str]:
    """Names of the RUNNING schedules that launch the SP500 job, whatever the schedule is called."""
    return sorted(
        name
        for name, (job_name, status) in rows.items()
        if job_name == dagster_defs.SP500_LIVE_JOB_NAME and status == dg.DefaultScheduleStatus.RUNNING.name
    )


def test_the_sp500_entry_of_the_contract_holds_a_status_and_no_other_gate() -> None:
    """Owner decision D5 of 2026-10-26: the status is the only gate of the SP500 tick. The packaged file
    that the daemon loads holds the entry `{key, status}` and no precondition. The deployed builder then
    registers the SP500 schedule as STOPPED from that one fact."""
    from importlib import resources

    from truealpha_contracts.environment_contract import ENVIRONMENT_CONTRACT_RESOURCE

    raw = json.loads(resources.files("truealpha_contracts.data").joinpath(ENVIRONMENT_CONTRACT_RESOURCE).read_text())
    entries = [entry for entry in raw["environments"]["production"]["universes"] if entry["key"] == "sp500"]

    assert entries == [{"key": "sp500", "status": "stopped"}], SP500_STOPPED_BECAUSE
    assert capture.is_universe_scheduled("sp500", "production") is False, SP500_STOPPED_BECAUSE
    built = dagster_defs.build_definitions("production")
    assert _schedule_rows(built)["sp500_live_schedule"] == (dagster_defs.SP500_LIVE_JOB_NAME, "STOPPED"), (
        SP500_STOPPED_BECAUSE
    )


@pytest.mark.parametrize(
    ("environment", "expected_status"), [("production", "STOPPED"), ("prod", "STOPPED"), ("staging", "RUNNING")]
)
def test_the_sp500_schedule_is_stopped_in_production_and_running_in_staging_with_registered_job(
    environment: str, expected_status: str
) -> None:
    """#1310 / #1661: S&P 500 stays STOPPED in production and is RUNNING in staging; its job stays registered."""
    built = dagster_defs.build_definitions(environment)

    sp500_row = _schedule_rows(built).get("sp500_live_schedule")
    assert sp500_row == (dagster_defs.SP500_LIVE_JOB_NAME, expected_status), SP500_STOPPED_BECAUSE
    assert dagster_defs.SP500_LIVE_JOB_NAME in {job.name for job in built.jobs or ()}


def test_the_sp500_universe_follows_environment_stop_and_qqq_schedules_both() -> None:
    """#1310 / #1651 / #1661: S&P 500 is stopped in production and scheduled in staging; QQQ runs in both."""
    for environment, expected in (("production", False), ("prod", False), ("staging", True)):
        assert capture.is_universe_scheduled("sp500", environment) is expected, (environment, SP500_STOPPED_BECAUSE)
        with pytest.raises(UnknownUniverse):
            capture.is_universe_scheduled("universe-list:sp500", environment)  # a lane name is no key
        assert load_environment_contract().is_head_scheduled("universe:sp500-us-2026-09-30", environment) is expected, (
            environment,
            SP500_STOPPED_BECAUSE,
        )
    for environment in ("production", "prod", "staging"):
        assert capture.is_universe_scheduled("qqq", environment) is True, environment
        assert load_environment_contract().is_head_scheduled("universe:qqq-us-2026-09-30", environment) is True, (
            environment
        )


def test_issue_1310_no_running_production_schedule_launches_the_sp500_tick() -> None:
    """#1310: the SP500 tick must not run by schedule while staging and production share one Twelve Data key.
    The test finds each RUNNING production schedule by the job it launches, not by its name."""
    rows = _schedule_rows(dagster_defs.build_definitions("production"))

    # The scan is not empty: the production rule still runs the other captures.
    assert rows["topt_live_schedule"][1] == "RUNNING"
    assert rows["qqq_live_schedule"][1] == "RUNNING"
    assert _running_sp500_schedules(rows) == [], SP500_STOPPED_BECAUSE


def test_issue_1310_the_deployed_module_loads_the_sp500_schedule_stopped_under_production(tmp_path: Path) -> None:
    """The production daemon runs `-m data_engine.dagster_defs`. That module binds each tick's default
    status when it loads. It does not call `build_definitions`. A new interpreter with ENVIRONMENT=production
    loads the same module. It reports the schedules that the production daemon registers."""
    import os
    import subprocess
    import sys

    probe = (
        "import json\n"
        "from data_engine import dagster_defs\n"
        "rows = {s.name: [s.job_name, s.default_status.name] for s in dagster_defs.defs.schedules}\n"
        "print(json.dumps(rows))\n"
    )
    finished = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=tmp_path,  # A temporary directory holds no `.env` file for the settings to read.
        env={**os.environ, "ENVIRONMENT": "production"},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    rows = {name: (job, status) for name, (job, status) in json.loads(finished.stdout.splitlines()[-1]).items()}

    # The probe ran as production: the other captures and core weekly schedules are RUNNING.
    assert rows["topt_live_schedule"][1] == "RUNNING" and rows["qqq_live_schedule"][1] == "RUNNING", rows
    assert rows["universe_refresh_schedule"][1] == "RUNNING", rows
    assert rows["standard_backfill_schedule"][1] == "RUNNING", rows
    assert rows["sp500_live_schedule"][1] == "STOPPED", SP500_STOPPED_BECAUSE
    assert rows["sp500_universe_refresh_schedule"][1] == "STOPPED", SP500_STOPPED_BECAUSE
    for plane_schedule in (
        "nport_monthly_schedule",
        "13f_quarterly_schedule",
        "form4_daily_schedule",
        "10k_annual_schedule",
    ):
        assert rows[plane_schedule][1] == "STOPPED", (plane_schedule, rows[plane_schedule])
    assert _running_sp500_schedules(rows) == [], SP500_STOPPED_BECAUSE


def test_a_stale_sp500_head_is_not_reported_by_the_nightly_served_head_check() -> None:
    """#1310: the nightly report-surface proof reads `stale_served_heads`.
    That check skips a head whose lane has no running schedule. A QQQ head of the same age stays in the report."""
    from data_engine.lanes.quality import stale_served_heads

    stale_rows = [
        ("universe:qqq-us-2026-09-30", "stale", "available", "older than 72 hours"),
        ("universe:sp500-us-2026-09-30", "stale", "available", "older than 72 hours"),
    ]

    class Result:
        def fetchall(self) -> list[tuple[str, str, str, str]]:
            return stale_rows

    class Connection:
        def execute(self, _sql: str) -> Result:
            return Result()

    assert stale_served_heads(Connection(), environment="production") == [
        "universe:qqq-us-2026-09-30 freshness=stale availability=available (older than 72 hours)"
    ], SP500_STOPPED_BECAUSE


# -- #1310: the contract is the only source of "stopped" -----------------------------------------------


def test_the_sp500_stop_is_read_from_the_contract_and_from_no_constant() -> None:
    """A probe loads `data_engine.dagster_defs` with a mutated contract: production flips `sp500` from
    `stopped` to `scheduled`, and staging flips `sp500` from `scheduled` to `stopped`. If any code kept
    a status constant of its own, both environments would ignore the mutation."""
    import os
    import subprocess
    import sys

    probe = (
        "import json\n"
        "from importlib import resources\n"
        "from truealpha_contracts import environment_contract as contract_module\n"
        "raw = json.loads(resources.files('truealpha_contracts.data').joinpath('environment_contract.v1.json').read_text())\n"
        "raw['environments']['production']['universes'][2] = {'key': 'sp500', 'status': 'scheduled'}\n"
        "raw['environments']['staging']['universes'][2] = {'key': 'sp500', 'status': 'stopped'}\n"
        "mutated = contract_module.EnvironmentContract.model_validate_json(json.dumps(raw))\n"
        "contract_module.load_environment_contract = lambda: mutated\n"
        "from data_engine import dagster_defs\n"
        "rows = {s.name: s.default_status.name for s in dagster_defs.defs.schedules}\n"
        "print(json.dumps(rows))\n"
    )
    statuses: dict[str, dict[str, str]] = {}
    for environment in ("production", "staging"):
        finished = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=Path(__file__).parent,  # a directory without a `.env` file
            env={**os.environ, "ENVIRONMENT": environment},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert finished.returncode == 0, finished.stderr
        statuses[environment] = json.loads(finished.stdout.splitlines()[-1])

    for schedule in ("sp500_live_schedule", "sp500_universe_refresh_schedule"):
        assert statuses["production"][schedule] == "RUNNING", f"{schedule} ignores production mutation"
        assert statuses["staging"][schedule] == "STOPPED", f"{schedule} ignores staging mutation"


def test_the_refresh_of_a_universe_follows_the_contract_of_the_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_is_source_refresh_enabled` refreshes a universe where the contract schedules it or lists it in
    `list_refresh` (#1523 D2), and the canary where the contract declares its tick. In the base contract,
    production stops SP500 while staging schedules both QQQ and SP500."""
    from data_engine.config import settings
    from data_engine.lanes import universe_refresh
    from truealpha_contracts.environment_contract import EnvironmentContract, load_environment_contract

    raw = json.loads(load_environment_contract().model_dump_json())
    raw["environments"]["production"]["universes"][2] = {"key": "sp500", "status": "scheduled"}
    raw["environments"]["staging"]["universes"][2] = {"key": "sp500", "status": "stopped"}
    mutated_contract = EnvironmentContract.model_validate_json(json.dumps(raw))

    class _Source:
        def __init__(self, etf: str) -> None:
            self.etf = etf

    def enabled() -> dict[str, bool]:
        return {etf: universe_refresh._is_source_refresh_enabled(_Source(etf)) for etf in ("qqq", "sp500", "canary")}

    monkeypatch.setattr(settings, "environment", "production")
    assert enabled() == {"qqq": True, "sp500": False, "canary": True}, SP500_STOPPED_BECAUSE
    monkeypatch.setattr(settings, "environment", "staging")
    assert enabled() == {"qqq": True, "sp500": True, "canary": True}
    assert capture.is_universe_scheduled("qqq", "staging") is True
    with pytest.raises(UnknownUniverse):
        universe_refresh._is_source_refresh_enabled(_Source("universe-the-contract-does-not-list"))

    monkeypatch.setattr(capture, "load_environment_contract", lambda: mutated_contract)
    monkeypatch.setattr(settings, "environment", "production")
    assert enabled() == {"qqq": True, "sp500": True, "canary": True}, (
        "a scheduled status in the contract schedules the SP500"
    )
    monkeypatch.setattr(settings, "environment", "staging")
    assert enabled() == {"qqq": True, "sp500": False, "canary": True}, "a stopped status stops staging SP500"


@pytest.mark.parametrize("environment", ["dev", "typo-in-app-env", ""])
def test_an_environment_the_contract_does_not_name_takes_the_staging_rule(environment: str) -> None:
    """An unrecognised ENVIRONMENT takes the staging rule (not production)."""
    from data_engine.environment_universes import rule_environment, scheduled_universe_names

    rows = _schedule_rows(dagster_defs.build_definitions(environment))

    assert rule_environment(environment) == "staging"
    assert scheduled_universe_names(environment) == ("topt", "universe-list:qqq", "universe-list:sp500")
    assert rows["topt_live_schedule"][1] == "RUNNING" and rows["canary_daily_schedule"][1] == "RUNNING"
    assert rows["qqq_live_schedule"][1] == "RUNNING" and rows["sp500_live_schedule"][1] == "RUNNING"
    assert rows["universe_refresh_schedule"][1] == "RUNNING"
    assert rows["nport_monthly_schedule"][1] == "STOPPED"


def test_the_production_alias_prod_is_production_for_the_universe_names() -> None:
    from data_engine.environment_universes import rule_environment, scheduled_universe_names

    assert rule_environment("prod") == rule_environment(" Production ") == "production"
    assert scheduled_universe_names("prod") == ("topt", "universe-list:qqq")


@pytest.mark.parametrize(("environment", "expected_share"), [("production", 480), ("staging", 320)])
def test_issue_1310_registered_schedules_fit_within_twelve_data_daily_allowance_when_sp500_is_scheduled(
    monkeypatch: pytest.MonkeyPatch,
    environment: str,
    expected_share: int,
) -> None:
    """#1310 acceptance: over the registered schedules, for each UTC day, the sum of
    (issuers x Twelve Data calls per issuer) over all scheduled ticks in one environment
    is at most the allowance left after the core path (the TOPT tick, the price refresh),
    even when `sp500_live_schedule` is RUNNING in production."""
    from datetime import date

    from data_engine.config import settings
    from data_engine.datahub.capture_core import (
        market_price_adapter,
        moomoo_origin,
        twelve_data_origin,
        universe_corpus,
    )
    from data_engine.datahub.capture_core.source_registrations import (
        RouteCell,
        RouteContext,
        origin_per_key_cost,
    )
    from data_engine.lanes import market_data, qqq_prices
    from data_engine.sources import gateway
    from truealpha_contracts.environment_contract import EnvironmentContract, load_environment_contract

    raw = json.loads(load_environment_contract().model_dump_json())
    raw["environments"]["production"]["universes"][2] = {"key": "sp500", "status": "scheduled"}
    scheduled_contract = EnvironmentContract.model_validate_json(json.dumps(raw))
    monkeypatch.setattr(capture, "load_environment_contract", lambda: scheduled_contract)

    monkeypatch.setattr(settings, "twelve_data_api_key", "test-key")
    monkeypatch.setattr(settings, "moomoo_kline_origin_enabled", True)
    monkeypatch.setattr(moomoo_origin, "_require_opend", lambda: None)

    built = dagster_defs.build_definitions(environment)
    running_schedules = {
        s.name: s for s in (built.schedules or ()) if s.default_status == dg.DefaultScheduleStatus.RUNNING
    }
    if environment == "production":
        assert "sp500_live_schedule" in running_schedules

    topt_corpus = universe_corpus.load_corpus(universe_corpus.TOPT_CORPUS_FILENAME)
    topt_symbols = {str(row[3]) for row in topt_corpus["denominator"]["instruments"]}
    # QQQ (Nasdaq-100) carries at most ~101 listings when no member overlaps with TOPT.
    qqq_outside_topt_count = 101

    # Issuers per universe: TOPT and canary from the contract/corpus; QQQ at upper bound; S&P 500 at full 503 scale.
    universe_issuers = {
        "topt": len(topt_symbols),
        "qqq": qqq_outside_topt_count,
        "sp500": 503,
        "canary": len(scheduled_contract.universes["canary"].membership.members),
    }

    calls_per_symbol = origin_per_key_cost("twelve-data:v1")
    assert calls_per_symbol == 2

    def tick_twelve_data_calls_per_issuer(universe_key: str) -> int:
        universe_id = f"{scheduled_contract.record(universe_key).id_prefix}2026-10-16"
        ctx = RouteContext(
            cutoff=datetime(2026, 10, 16, 22, 15, tzinfo=UTC),
            cutoff_date=date(2026, 10, 16),
            price_cutoff_date=date(2026, 10, 16),
            partition_start=datetime(2026, 10, 16, tzinfo=UTC),
            universe_published_at=None,
            coordinates={},
            connection=None,
            universe_id=universe_id,
        )
        cells = [RouteCell("wi-1", "market-price", "issuer:cik:1", "inst:1", "listing:xnas:aapl", "AAPL")]
        adapter = market_price_adapter.build_route(ctx, cells)
        has_td = any(o.origin == twelve_data_origin.ORIGIN for o in adapter._corroborating_origins)
        return calls_per_symbol if has_td else 0

    assert tick_twelve_data_calls_per_issuer("sp500") == 0
    assert tick_twelve_data_calls_per_issuer("topt") == calls_per_symbol

    capacity = gateway.CAPACITIES["twelvedata"].in_environment(environment)
    assert capacity is not None and capacity.daily_budget == expected_share

    from cron_schedule import Cron as cron_tool

    # Check every UTC day across a full week (Monday through Sunday).
    for day_offset in range(7):
        day_start = datetime(2026, 10, 12, tzinfo=UTC) + timedelta(days=day_offset)
        day_end = day_start + timedelta(days=1) - timedelta(seconds=1)

        core_calls = 0
        if "market_data_refresh_schedule" in running_schedules:
            fires = cron_tool.parse(market_data.MARKET_DATA_REFRESH_CRON).fires_between(day_start, day_end)
            # Mid-month weekday refresh fetches the 2 daily series per TOPT symbol (#1411 K4 D2).
            core_calls += len(fires) * len(topt_symbols) * calls_per_symbol
        if "topt_live_schedule" in running_schedules:
            fires = cron_tool.parse(str(running_schedules["topt_live_schedule"].cron_schedule)).fires_between(
                day_start, day_end
            )
            # Worst-case TOPT tick without price-store hit (e.g. weekend or fresh session).
            core_calls += len(fires) * universe_issuers["topt"] * tick_twelve_data_calls_per_issuer("topt")

        allowance_after_core = capacity.daily_budget - core_calls
        assert allowance_after_core > 0

        non_core_calls = 0
        if "qqq_price_refresh_schedule" in running_schedules:
            fires = cron_tool.parse(qqq_prices.QQQ_PRICE_REFRESH_CRON).fires_between(day_start, day_end)
            non_core_calls += len(fires) * qqq_prices.need_credits(qqq_outside_topt_count)
        for tick in capture.TICKS:
            if tick.key == "topt" or tick.schedule_name not in running_schedules:
                continue
            fires = cron_tool.parse(str(running_schedules[tick.schedule_name].cron_schedule)).fires_between(
                day_start, day_end
            )
            # QQQ symbols refreshed by qqq_prices or overlapped with TOPT read from store/landed keys;
            # worst-case unstored QQQ half is need_credits, while S&P 500 is 503 * tick_twelve_data_calls_per_issuer('sp500').
            if tick.key == "qqq":
                tick_demand = qqq_prices.need_credits(universe_issuers["qqq"])
            else:
                tick_demand = universe_issuers[tick.key] * tick_twelve_data_calls_per_issuer(tick.key)
            non_core_calls += len(fires) * tick_demand

        assert non_core_calls <= allowance_after_core, (
            f"{environment} day {day_start.date()}: non-core Twelve Data demand {non_core_calls} "
            f"exceeds allowance {allowance_after_core} left after core ({core_calls}/{capacity.daily_budget})"
        )


def test_qqq_prices_separates_404_unavailable_from_failed_and_deprioritizes_unavailable(monkeypatch) -> None:
    from datetime import date

    from data_engine.datahub.market_prices import TwelveDataApiError
    from data_engine.lanes import qqq_prices

    ordered = qqq_prices.refresh_order(
        ["WBD", "AAPL", "MSFT", "EA"],
        {"MSFT": date(2026, 11, 20)},
        unavailable={"EA", "WBD"},
    )
    assert ordered == ["AAPL", "MSFT", "EA", "WBD"]

    budget = qqq_prices.CreditBudget(share=100, ceiling=80, reserve=0, spent_today=0, need=10, credits=20)
    outcome = qqq_prices.RefreshOutcome(environment="staging", targets=2, budget=budget, planned=("EA", "OKSYM"))

    class _FakeClient:
        call_count = 0

    def _fake_ingest(symbol: str, **_k) -> dict[str, int]:
        _FakeClient.call_count += 2
        if symbol == "EA":
            raise TwelveDataApiError(
                "Twelve Data error 404: This symbol is available starting with the Pro or Venture plan"
            )
        return {"splits": 1}

    monkeypatch.setattr(qqq_prices, "ingest_daily_series", _fake_ingest)
    qqq_prices._fetch(
        outcome,
        connection=None,  # type: ignore[arg-type]
        client=_FakeClient(),  # type: ignore[arg-type]
        now=datetime(2026, 11, 26, tzinfo=UTC),
        commit=lambda: None,
    )
    assert outcome.failed == {}
    assert "EA" in outcome.unavailable
    assert outcome.stored == ["OKSYM"]


def test_standard_history_schedule_filters_to_scheduled_universes(monkeypatch) -> None:
    from data_engine.lanes import standards

    monkeypatch.setattr(standards, "scheduled_universe_names", lambda: ("topt", "universe-list:qqq"))
    tick = datetime(2026, 11, 23, 9, 7, tzinfo=UTC)
    context = dg.build_schedule_context(scheduled_execution_time=tick)
    reqs = list(standards.standard_history_schedule.evaluate_tick(context).run_requests)
    universes = [r.run_config["ops"]["run_standard_history"]["config"]["universe"] for r in reqs]
    assert sorted(universes) == ["topt", "universe-list:qqq"]
    assert "universe-list:sp500" not in universes


def test_preview_environment_sets_every_dagster_schedule_stopped() -> None:
    """Q09: Every Dagster schedule resolves from environment_contract.v1.json and stays STOPPED in preview."""
    for env_name in ("preview", "pr", "canary", "preview/pr-123"):
        preview_defs = dagster_defs.build_definitions(env_name)
        schedules = list(preview_defs.schedules or ())
        assert schedules
        running = [sched.name for sched in schedules if sched.default_status != dg.DefaultScheduleStatus.STOPPED]
        assert running == [], f"{env_name} (live_vendor_calls=false) must keep all schedules STOPPED: {running}"

    staging_defs = dagster_defs.build_definitions("staging")
    staging_status = {sched.name: sched.default_status for sched in (staging_defs.schedules or ())}
    for live_name in (
        "output_invariants_schedule",
        "datahub_confidence_report_schedule",
        "model_key_health_schedule",
        "job_run_health_schedule",
        "topt_baseline_schedule",
        "standard_backfill_schedule",
        "standard_history_schedule",
        "head_reports_schedule",
        "nightly_backtest_schedule",
        "strategy_history_schedule",
        "macro_data_refresh_schedule",
        "market_data_refresh_schedule",
    ):
        assert staging_status[live_name] == dg.DefaultScheduleStatus.RUNNING, live_name
