"""The run queue holds backlog runs while the checks of a new deployment run (infra2#2545)."""

from __future__ import annotations

import time

from dagster._core.run_coordinator.queued_run_coordinator import QueuedRunCoordinator, RunQueueConfig

from data_engine.run_launcher import BACKLOG_RUN_TAG

#: A deploy restarts the daemon. The checks of the deploy on this stack end within this time.
DEPLOY_SETTLE_SECONDS = 1200

#: The daemon imports this module when it starts.
_DAEMON_STARTED = time.monotonic()


class DeploySettleRunCoordinator(QueuedRunCoordinator):
    """The queue of dagster.yaml, plus a limit of 0 on backlog runs for the settle window.

    A held run stays QUEUED and starts when the window ends. Other runs keep the slots.
    """

    def get_run_queue_config(self) -> RunQueueConfig:
        config = super().get_run_queue_config()
        if time.monotonic() - _DAEMON_STARTED >= DEPLOY_SETTLE_SECONDS:
            return config
        hold = {"key": BACKLOG_RUN_TAG, "value": "true", "limit": 0}
        return config._replace(tag_concurrency_limits=[*(config.tag_concurrency_limits or ()), hold])
