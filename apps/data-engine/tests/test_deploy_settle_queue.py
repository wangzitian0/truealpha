"""infra2#2545: a deploy does not put backlog runs beside the checks of that deploy.

A deploy restarts the daemon. It interrupted a standard backfill, the backfill started again at
once, and the post-deploy page walk on the same host ran out of its time limit.

#2166: the walk ran out of its time limit again with the backfills held. The TOPT tick that a
Staging deploy queues beside its boot canary ran at that time.
"""

from __future__ import annotations

import logging
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import dagster as dg
import pytest
import yaml
from dagster._core.definitions.selector import JobSubsetSelector
from dagster._core.execution.api import create_execution_plan
from dagster._core.remote_origin import (
    GrpcServerCodeLocationOrigin,
    InProcessCodeLocationOrigin,
    RemoteJobOrigin,
    RemoteRepositoryOrigin,
)
from dagster._core.test_utils import InProcessTestWorkspaceLoadTarget, create_test_daemon_workspace_context, freeze_time
from dagster._core.types.loadable_target_origin import LoadableTargetOrigin
from dagster._core.utils import make_new_run_id
from dagster._daemon.auto_run_reexecution.auto_run_reexecution import consume_new_runs_for_automatic_reexecution
from dagster._daemon.run_coordinator.queued_run_coordinator_daemon import QueuedRunCoordinatorDaemon
from dagster._daemon.sensor import execute_sensor_iteration
from data_engine import db
from data_engine.config import settings
from data_engine.dagster_defs import build_definitions
from data_engine.lanes import standards as standards_lane
from data_engine.run_launcher import BACKLOG_RUN_TAG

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


# The tests below use Dagster's own daemons on the deployed code location. Only the warehouse is fake.

REPOSITORY = "__repository__"


class _Warehouse:
    """The reads of the sensors. It has new entity evidence and no manual trigger request."""

    def __enter__(self) -> _Warehouse:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, sql: str, _params: Any = None) -> _Warehouse:
        self._row: tuple[Any, ...] | None = None
        if "entity_evidence_watermark" in sql:
            self._row = (datetime(2026, 12, 23, tzinfo=UTC),)
        elif "entity_backfill_due" in sql:
            self._row = ("new evidence",)
        elif "from mart.served_head h join mart.served_artifact" in sql:
            # The card sensor finds a head that it has no cursor for, as on the first deploy.
            self._row = ("capture-run:" + "c" * 64, datetime(2026, 12, 23, tzinfo=UTC))
        return self

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._row

    def fetchall(self) -> list[tuple[Any, ...]]:
        return []

    def commit(self) -> None:
        return None


@contextmanager
def _deployed_stack() -> Iterator[tuple[dg.DagsterInstance, Any]]:
    """A daemon workspace over `data_engine.dagster_defs` with the run queue of dagster.yaml."""
    target = InProcessTestWorkspaceLoadTarget(
        InProcessCodeLocationOrigin(
            loadable_target_origin=LoadableTargetOrigin(module_name="data_engine.dagster_defs"),
            location_name="data_engine.dagster_defs",
        )
    )
    with (
        dg.instance_for_test(
            overrides={**_instance_config(), "run_retries": {"enabled": True, "max_retries": 1}}
        ) as instance,
        create_test_daemon_workspace_context(target, instance) as workspace,
    ):
        yield instance, workspace


def _dequeued_after(instance: dg.DagsterInstance, monkeypatch: pytest.MonkeyPatch, seconds: float) -> set[str]:
    """The jobs that the queue daemon would launch this long after the daemon start."""
    coordinator_module = sys.modules[type(instance.run_coordinator).__module__]
    with monkeypatch.context() as clock:
        clock.setattr(coordinator_module, "_DAEMON_STARTED", 0.0, raising=False)
        clock.setattr(time, "monotonic", lambda: seconds)
        return _dequeued(instance)


def test_after_a_staging_deploy_only_the_canary_run_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every sensor of the deployed code location runs, as after a Staging deploy of a new image."""
    warehouse = _Warehouse()
    monkeypatch.setattr(db, "connect", lambda **_kwargs: warehouse)
    monkeypatch.setattr(settings, "environment", "staging")
    monkeypatch.setattr(settings, "image_digest", "sha256:" + "a" * 64)
    monkeypatch.setattr(standards_lane, "scheduled_universe_names", lambda: ("topt",))
    monkeypatch.setattr(standards_lane, "standards_to_run", lambda _name: ("segment_revenue",))
    monkeypatch.setattr(standards_lane, "never_backfilled", lambda *_a, **_k: [("topt", "segment_revenue")])
    # The head report sensor has no governed head to follow here.
    monkeypatch.setattr(
        standards_lane.question_coverage,
        "governed_head_of",
        lambda *_a: standards_lane.question_coverage.NoHead("no head"),
    )
    logger = logging.getLogger(__name__)
    deployed_at = datetime(2026, 12, 23, 10, 28, tzinfo=UTC)

    with _deployed_stack() as (instance, workspace):
        # The catch-up sensor arms on the new image first and asks on its next evaluation.
        for moment in (deployed_at, deployed_at + timedelta(seconds=901)):
            with freeze_time(moment):
                list(execute_sensor_iteration(workspace, logger, None, None))

        queued = sorted(run.job_name for run in instance.get_runs())
        assert queued == [
            "canary_live_pipeline",
            "entity_identity_backfill",
            *["research_card_materialization_pipeline"] * 3,
            "standard_backfill_pipeline",
            "topt_live_pipeline",
        ]
        assert _dequeued_after(instance, monkeypatch, 0.0) == {"canary_live_pipeline"}
        assert _dequeued_after(instance, monkeypatch, 1199.0) == {"canary_live_pipeline"}

        # After the window every queued run starts, two at a time.
        started: set[str] = set()
        while batch := _dequeued_after(instance, monkeypatch, 1200.0):
            started |= batch
            for run in instance.get_runs():
                if run.job_name in batch:
                    instance.delete_run(run.run_id)
        assert started == set(queued)


@pytest.mark.parametrize("backlog_job", BACKLOG_JOBS)
def test_the_retry_of_a_backlog_run_that_a_deploy_killed_waits(
    backlog_job: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run monitor fails a run whose worker is gone, and `run_retries` queues it again.

    The killed run comes from an image that set no backlog tag. The retry takes the tags of the
    deployed job, so the queue still holds it.
    """
    jobs = {job.name: job for job in build_definitions("staging").resolve_all_job_defs()}
    old_job = jobs[backlog_job].graph.to_job(name=backlog_job)
    cutoff = "2026-12-23T10:00:00+00:00"
    run_config = {
        "standard_backfill_pipeline": standards_lane.backfill_run_config(cutoff, "topt"),
        "standard_history_backfill_pipeline": standards_lane.history_run_config(cutoff, "topt"),
    }.get(backlog_job)
    config = run_config.to_config_dict() if run_config else {}

    with _deployed_stack() as (instance, workspace):
        location = workspace.create_request_context().get_code_location("data_engine.dagster_defs")
        remote_job = location.get_job(
            JobSubsetSelector(
                location_name=location.name, repository_name=REPOSITORY, job_name=backlog_job, op_selection=None
            )
        )
        killed = instance.create_run_for_job(
            old_job,
            run_config=config,
            execution_plan=create_execution_plan(old_job, run_config=config),
            remote_job_origin=remote_job.get_remote_origin(),
            job_code_origin=remote_job.get_python_origin(),
        )
        assert BACKLOG_RUN_TAG not in killed.tags
        instance.report_run_failed(killed, "run worker lost")

        list(
            consume_new_runs_for_automatic_reexecution(
                workspace, instance.get_run_records(), logging.getLogger(__name__)
            )
        )

        (retry,) = [run for run in instance.get_runs() if run.parent_run_id == killed.run_id]
        assert retry.status == dg.DagsterRunStatus.QUEUED
        assert retry.tags[BACKLOG_RUN_TAG] == "true"
        assert _dequeued_after(instance, monkeypatch, 1199.0) == set()
        assert _dequeued_after(instance, monkeypatch, 1200.0) == {backlog_job}
