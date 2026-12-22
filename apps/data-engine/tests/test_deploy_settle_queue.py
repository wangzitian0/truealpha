"""infra2#2545: a deploy does not put backlog runs beside the checks of that deploy.

A deploy restarts the daemon. It interrupted a standard backfill, the backfill started again at
once, and the post-deploy page walk on the same host ran out of its time limit.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import dagster as dg
import pytest
import yaml
from dagster._core.remote_origin import GrpcServerCodeLocationOrigin, RemoteJobOrigin, RemoteRepositoryOrigin
from dagster._core.utils import make_new_run_id
from dagster._daemon.run_coordinator.queued_run_coordinator_daemon import QueuedRunCoordinatorDaemon
from data_engine.dagster_defs import build_definitions

pytestmark = [pytest.mark.gate, pytest.mark.smoke]

DAGSTER_YAML = Path(__file__).resolve().parents[1] / "dagster.yaml"
BACKLOG_JOBS = ("standard_backfill_pipeline", "standard_history_backfill_pipeline", "entity_identity_backfill")
CANARY_JOB = "canary_live_pipeline"
#: A queued run names its code location. The queue reads the name and calls nothing.
CODE_LOCATION = RemoteRepositoryOrigin(GrpcServerCodeLocationOrigin(host="localhost", port=4000), "repository")


def _instance_config() -> dict:
    """The run queue of the deployed dagster.yaml, without its Postgres storage."""
    config = yaml.safe_load(DAGSTER_YAML.read_text(encoding="utf-8"))
    return {key: config[key] for key in ("run_coordinator", "run_queue") if key in config}


def _dequeued(instance: dg.DagsterInstance) -> set[str]:
    """The jobs that the queue daemon of Dagster would launch now."""
    daemon = QueuedRunCoordinatorDaemon(interval_seconds=1)
    runs = daemon._get_runs_to_dequeue(instance, instance.get_concurrency_config(), fixed_iteration_time=None)
    return {run.job_name for run in runs}


@pytest.mark.parametrize("backlog_job", BACKLOG_JOBS)
@pytest.mark.parametrize("environment", ["staging", "production"])
def test_a_backlog_run_waits_after_a_deploy_and_then_starts(
    environment: str, backlog_job: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = {job.name: job for job in build_definitions(environment).resolve_all_job_defs()}
    with dg.instance_for_test(overrides=_instance_config()) as instance:
        for name in (backlog_job, CANARY_JOB):
            run = dg.DagsterRun(
                job_name=name,
                run_id=make_new_run_id(),
                status=dg.DagsterRunStatus.QUEUED,
                tags=jobs[name].tags,
                remote_job_origin=RemoteJobOrigin(CODE_LOCATION, name),
            )
            instance.add_run(run)

        # The daemon started at time 0 of this clock.
        clock = [0.0]
        coordinator_module = sys.modules[type(instance.run_coordinator).__module__]
        monkeypatch.setattr(coordinator_module, "_DAEMON_STARTED", 0.0, raising=False)
        monkeypatch.setattr(time, "monotonic", lambda: clock[0])

        # For 20 minutes the backlog run waits, and the canary run of the deploy starts.
        for seconds in (0.0, 1199.0):
            clock[0] = seconds
            assert _dequeued(instance) == {CANARY_JOB}, seconds

        # Then the same queued run starts.
        clock[0] = 1200.0
        assert _dequeued(instance) == {backlog_job, CANARY_JOB}
