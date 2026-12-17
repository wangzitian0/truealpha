"""The deployable Dagster entrypoint (#27): real graph construction and schedule determinism."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

import dagster as dg
import pytest
from data_engine import dagster_defs
from data_engine.config import settings
from data_engine.dagster_defs import (
    LiveTickConfig,
    defs,
    topt_live_schedule,
)
from data_engine.datahub.capture_core.composition import live_version_for
from data_engine.lanes import LANE_MODULES, capture, lane_definitions
from data_engine.lanes.capture import tick_cron
from truealpha_contracts import universes

pytestmark = pytest.mark.smoke

IMPORTED_NOT_OWNED: dict[str, set[str]] = {"data_engine.lanes.triggers": {"jobs"}}


def test_defs_is_exactly_the_union_of_the_registered_lanes() -> None:
    """`dagster -m data_engine.dagster_defs` builds hermetically as the exact union of registered lanes."""
    assert isinstance(defs, dg.Definitions)
    lanes = lane_definitions()
    assert set(lanes) == set(LANE_MODULES)

    def names(definitions: dg.Definitions, attribute: str) -> set[str]:
        return {item.name for item in getattr(definitions, attribute) or ()}

    for attribute in ("jobs", "schedules", "sensors"):
        declared = set().union(*(names(lane, attribute) for lane in lanes.values()))
        assert names(defs, attribute) == declared, f"root {attribute} != union of lane {attribute}"
    assert names(defs, "jobs"), "the lanes declare no job at all"
    defs.get_repository_def()


def test_every_lane_module_is_registered() -> None:
    package = Path(capture.__file__).parent
    on_disk = {f"data_engine.lanes.{path.stem}" for path in package.glob("*.py") if path.stem != "__init__"}
    assert on_disk == set(LANE_MODULES)


def test_every_definition_a_lane_module_declares_is_in_its_defs() -> None:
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
    assert topt_live_schedule.default_status == dg.DefaultScheduleStatus.RUNNING
    assert topt_live_schedule.cron_schedule == tick_cron("topt", settings.environment)

    tick = datetime(2026, 7, 20, 6, 15, 0, tzinfo=UTC)
    context = dg.build_schedule_context(scheduled_execution_time=tick)
    first = topt_live_schedule(context)
    second = topt_live_schedule(context)
    assert first.run_key == second.run_key == tick.isoformat()
    assert first.run_config["ops"]["run_topt_live_tick"]["config"]["executed_at"] == tick.isoformat()

    later = dg.build_schedule_context(scheduled_execution_time=datetime(2026, 7, 20, 7, 15, 0, tzinfo=UTC))
    assert topt_live_schedule(later).run_key != first.run_key


def test_no_schedule_ever_forces_a_fetch() -> None:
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
    assert live_version_for(tick) == live_version_for(tick)
    assert live_version_for(datetime(2026, 7, 20, 7, 15, 0, tzinfo=UTC)) != live_version_for(tick)


def test_packaged_corpus_matches_the_tests_fixture_byte_for_byte() -> None:
    packaged = resources.files("data_engine.datahub.data").joinpath("corpus.v1.json").read_bytes()
    fixture = (
        Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "capture_control" / "corpus.v1.json"
    ).read_bytes()
    assert hashlib.sha256(packaged).hexdigest() == hashlib.sha256(fixture).hexdigest()


def test_the_two_environments_never_tick_at_the_same_instant() -> None:
    production = tick_cron("topt", "production")
    staging = tick_cron("topt", "staging")
    assert production != staging
    for cron in (production, staging):
        minute, hour, dom, month, dow = cron.split()
        assert (hour, dom, month, dow) == ("22", "*", "*", "*")
        assert 0 <= int(minute) <= 59
    assert abs(int(production.split()[0]) - int(staging.split()[0])) >= 30
    assert tick_cron("topt", "prod") == production
    assert tick_cron("topt", "PRODUCTION") == production
    assert tick_cron("topt", "dev") == staging


def test_changing_topt_cron_in_variant_changes_topt_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    real_record = universes.record
    original = real_record("topt")
    variant = original.model_copy(update={"cron": {"production": "42 11 * * *", "staging": "15 22 * * *"}})
    monkeypatch.setattr(universes, "record", lambda k: variant if k == "topt" else real_record(k))
    monkeypatch.setattr(capture, "record", lambda k: variant if k == "topt" else real_record(k))
    defs_prod = capture.build_definitions("production")
    schedule = defs_prod.get_schedule_def("topt_live_schedule")
    assert schedule.cron_schedule == "42 11 * * *"


def test_every_declared_tick_is_deployed_under_its_own_names_and_is_a_trigger_target() -> None:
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


def test_the_strategy_history_job_and_schedule_are_deployed_and_follow_the_tick() -> None:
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


def _schedule_rows(definitions: dg.Definitions) -> dict[str, tuple[str, str]]:
    return {
        schedule.name: (schedule.job_name, schedule.default_status.name) for schedule in definitions.schedules or ()
    }


@pytest.mark.parametrize(
    ("environment", "expected_status"), [("production", "STOPPED"), ("prod", "STOPPED"), ("staging", "RUNNING")]
)
def test_the_sp500_schedule_is_stopped_in_production_and_running_in_staging(
    environment: str, expected_status: str
) -> None:
    built = dagster_defs.build_definitions(environment)
    assert _schedule_rows(built).get("sp500_live_schedule") == (dagster_defs.SP500_LIVE_JOB_NAME, expected_status)
    assert dagster_defs.SP500_LIVE_JOB_NAME in {job.name for job in built.jobs or ()}


def test_issue_1310_no_running_production_schedule_launches_the_sp500_tick() -> None:
    rows = _schedule_rows(dagster_defs.build_definitions("production"))
    assert rows["topt_live_schedule"][1] == "RUNNING"
    assert rows["qqq_live_schedule"][1] == "RUNNING"
    running_sp500 = [
        name
        for name, (job_name, status) in rows.items()
        if job_name == dagster_defs.SP500_LIVE_JOB_NAME and status == dg.DefaultScheduleStatus.RUNNING.name
    ]
    assert running_sp500 == []


@pytest.mark.parametrize("environment", ["dev", "typo-in-app-env", ""])
def test_unrecognized_environment_takes_staging_rule_and_preview_stops_all_schedules(environment: str) -> None:
    from data_engine.environment_universes import rule_environment, scheduled_universe_names

    rows = _schedule_rows(dagster_defs.build_definitions(environment))
    assert rule_environment(environment) == "staging"
    assert scheduled_universe_names(environment) == ("topt", "universe-list:qqq", "universe-list:sp500")
    assert rows["topt_live_schedule"][1] == "RUNNING" and rows["sp500_live_schedule"][1] == "RUNNING"

    for env_name in ("preview", "branch-feat-1", "canary", "preview/commit-abcdef1"):
        preview_defs = dagster_defs.build_definitions(env_name)
        running = [
            s.name for s in (preview_defs.schedules or ()) if s.default_status != dg.DefaultScheduleStatus.STOPPED
        ]
        assert running == [], env_name
