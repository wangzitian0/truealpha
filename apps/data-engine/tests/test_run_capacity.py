"""C1 OOM guard: Dagster run queue ceiling, in-process executor, and worker-loss retries (#1467, #1649)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import dagster as dg
import pytest
import yaml
from dagster._core.instance.ref import InstanceRef
from data_engine.dagster_defs import build_definitions, defs
from data_engine.lanes.quality import WAITS_FOR_RUNS_TAG
from data_engine.lanes.standards import STANDARD_HISTORY_JOB_NAME, _build_standard_history_schedule
from data_engine.run_launcher import STANDARDS_RUN_TAG
from truealpha_contracts.environment_contract import UTILIZATION_CEILING, load_environment_contract

pytestmark = [pytest.mark.gate, pytest.mark.smoke]

DAGSTER_YAML = Path(__file__).resolve().parents[1] / "dagster.yaml"
CAPACITY = load_environment_contract().code_server_capacity


def _held_mib(runs: int) -> int:
    return CAPACITY.server_processes * CAPACITY.server_mib + runs * CAPACITY.processes_per_run * CAPACITY.run_mib


def test_run_queue_fits_oom_ceiling_and_caps_waiting_runs() -> None:
    queue = InstanceRef.from_dir(str(DAGSTER_YAML.parent)).run_coordinator.get_run_queue_config()
    runs = queue.max_concurrent_runs
    assert runs == CAPACITY.max_concurrent_runs
    assert _held_mib(runs) <= UTILIZATION_CEILING * CAPACITY.ceiling_mib
    assert _held_mib(runs + 1) > UTILIZATION_CEILING * CAPACITY.ceiling_mib
    assert _held_mib(runs) <= CAPACITY.ceiling_mib
    waits = [lim for lim in queue.tag_concurrency_limits if lim["key"] == WAITS_FOR_RUNS_TAG]
    assert len(waits) == 1 and waits[0]["value"] == "true" and waits[0]["limit"] < runs

    config = yaml.safe_load(DAGSTER_YAML.read_text(encoding="utf-8"))
    assert config["run_retries"] == {"enabled": True, "max_retries": 1, "retry_on_asset_or_op_failure": False}


def test_every_deployed_job_uses_in_process_executor() -> None:
    assert CAPACITY.processes_per_run == 1
    for scope, jobs in (
        ("root", list(defs.resolve_all_job_defs())),
        ("production", list(build_definitions("production").resolve_all_job_defs())),
        ("staging", list(build_definitions("staging").resolve_all_job_defs())),
    ):
        assert len(jobs) >= 15, scope
        assert [j.name for j in jobs if j.executor_def.name != "in_process"] == [], scope


def test_standard_runs_hold_one_slot_at_a_time_in_every_environment() -> None:
    """#2158: a standard backfill or history run never shares the two slots with another one."""
    queue = InstanceRef.from_dir(str(DAGSTER_YAML.parent)).run_coordinator.get_run_queue_config()
    limits = [lim for lim in queue.tag_concurrency_limits if lim["key"] == STANDARDS_RUN_TAG]
    assert len(limits) == 1 and limits[0]["value"] == "true" and limits[0]["limit"] == 1
    for environment in ("production", "staging"):
        jobs = {j.name: j for j in build_definitions(environment).resolve_all_job_defs()}
        for name in (STANDARD_HISTORY_JOB_NAME, "standard_backfill_pipeline"):
            assert jobs[name].tags.get(STANDARDS_RUN_TAG) == "true", (environment, name)


def test_the_weekly_history_runs_the_universes_the_contract_names_for_history() -> None:
    """#2158: Staging proves sp500 for production, but no gate reads its 36-month history."""
    contract = load_environment_contract()
    assert contract.scheduled_universes("staging") == ("topt", "qqq", "sp500")
    assert contract.standard_history_universes("staging") == ("topt", "qqq")
    assert contract.standard_history_universes("production") == ("topt", "qqq")


@pytest.mark.parametrize(
    ("environment", "universes"),
    [("staging", ["topt", "universe-list:qqq"]), ("production", ["topt", "universe-list:qqq"])],
)
def test_the_history_schedule_requests_only_the_history_universes(environment: str, universes: list[str]) -> None:
    schedule = _build_standard_history_schedule(environment)
    context = dg.build_schedule_context(scheduled_execution_time=datetime(2026, 12, 28, 9, 7, tzinfo=UTC))
    requests = schedule.evaluate_tick(context).run_requests
    assert [r.run_config["ops"]["run_standard_history"]["config"]["universe"] for r in requests] == universes
