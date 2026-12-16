"""Deployable Dagster definitions across all lanes (#27, #731)."""

import logging
import os
import sys
from collections.abc import Mapping, Sequence

import dagster as dg
from infra2_sdk.config import EnvironmentManifest
from infra2_sdk.telemetry import Telemetry

from data_engine.config import Settings, settings
from data_engine.lanes import LANE_MODULES, lane_definitions
from data_engine.lanes.capture import (
    CANARY_JOB_NAME,
    QQQ_LIVE_JOB_NAME,
    SP500_LIVE_JOB_NAME,
    TICKS,
    TOPT_LIVE_JOB_NAME,
    LiveTickConfig,
    canary_daily_schedule,
    qqq_live_schedule,
    run_sp500_live_tick,
    run_topt_live_tick,
    sp500_live_pipeline_job,
    sp500_live_schedule,
    topt_live_schedule,
)
from data_engine.lanes.entity_identity import ENTITY_BACKFILL_JOB_NAME, entity_identity_backfill_sensor
from data_engine.lanes.standards import (
    FORM4_DAILY_CRON,
    FORM4_DAILY_SCHEDULE_NAME,
    NPORT_MONTHLY_CRON,
    NPORT_MONTHLY_SCHEDULE_NAME,
    STANDARD_BACKFILL_JOB_NAME,
    STANDARDS_PLANE_CRONS,
    TENK_ANNUAL_CRON,
    TENK_ANNUAL_SCHEDULE_NAME,
    THIRTEENF_QUARTERLY_CRON,
    THIRTEENF_QUARTERLY_SCHEDULE_NAME,
    form4_daily_schedule,
    nport_monthly_schedule,
    tenk_annual_schedule,
    thirteenf_quarterly_schedule,
)
from data_engine.lanes.triggers import pipeline_trigger_sensor
from data_engine.lanes.universe_refresh import (
    SP500_UNIVERSE_REFRESH_CRON,
    SP500_UNIVERSE_REFRESH_SCHEDULE_NAME,
    UNIVERSE_REFRESH_JOB_NAME,
    sp500_universe_refresh_schedule,
)
from data_engine.run_launcher import MonitoredRunLauncher

__all__ = [
    "CANARY_JOB_NAME",
    "ENTITY_BACKFILL_JOB_NAME",
    "FORM4_DAILY_CRON",
    "FORM4_DAILY_SCHEDULE_NAME",
    "LANE_MODULES",
    "MonitoredRunLauncher",
    "NPORT_MONTHLY_CRON",
    "NPORT_MONTHLY_SCHEDULE_NAME",
    "QQQ_LIVE_JOB_NAME",
    "SP500_LIVE_JOB_NAME",
    "SP500_UNIVERSE_REFRESH_CRON",
    "SP500_UNIVERSE_REFRESH_SCHEDULE_NAME",
    "STANDARD_BACKFILL_JOB_NAME",
    "STANDARDS_PLANE_CRONS",
    "TENK_ANNUAL_CRON",
    "TENK_ANNUAL_SCHEDULE_NAME",
    "THIRTEENF_QUARTERLY_CRON",
    "THIRTEENF_QUARTERLY_SCHEDULE_NAME",
    "TICKS",
    "TOPT_LIVE_JOB_NAME",
    "UNIVERSE_REFRESH_JOB_NAME",
    "LiveTickConfig",
    "build_definitions",
    "canary_daily_schedule",
    "defs",
    "entity_identity_backfill_sensor",
    "form4_daily_schedule",
    "nport_monthly_schedule",
    "pipeline_trigger_sensor",
    "qqq_live_schedule",
    "record_boot_heartbeat",
    "run_sp500_live_tick",
    "run_topt_live_tick",
    "sp500_live_pipeline_job",
    "sp500_live_schedule",
    "sp500_universe_refresh_schedule",
    "tenk_annual_schedule",
    "thirteenf_quarterly_schedule",
    "topt_live_schedule",
]

_TELEMETRY = Telemetry.init(
    "truealpha",
    manifest=EnvironmentManifest.from_model(
        Settings,
        source="apps/data-engine",
        include_shared_env=("runtime_identity", "telemetry", "analytics"),
    ),
    log_level=logging.INFO,
)
for _noisy_logger in ("dagster", "grpc", "httpx", "httpcore"):
    logging.getLogger(_noisy_logger).setLevel(logging.WARNING)


def with_in_process_executor(definitions: dg.Definitions) -> dg.Definitions:
    return dg.Definitions.merge(definitions, dg.Definitions(executor=dg.in_process_executor))


def build_definitions(environment: str = settings.environment) -> dg.Definitions:
    return with_in_process_executor(dg.Definitions.merge(*lane_definitions(environment).values()))


defs = with_in_process_executor(dg.Definitions.merge(*lane_definitions().values()))


def record_boot_heartbeat(
    *,
    is_deployed: bool | None = None,
    environ: Mapping[str, str] | None = None,
    argv: Sequence[str] | None = None,
) -> bool:
    """Persist boot identity only after Dagster definitions load in a deployed server process."""
    if not (settings.is_deployed if is_deployed is None else is_deployed):
        return False
    args = sys.argv if argv is None else argv
    if any("execute_run" in arg for arg in args):
        return False
    env = os.environ if environ is None else environ
    git_sha = (env.get("GIT_COMMIT_SHA") or "").strip()
    db_url = (env.get("DATABASE_URL") or "").strip()
    if not git_sha or git_sha == "unknown" or not db_url:
        return False
    image_digest = (env.get("IMAGE_DIGEST") or "").strip()
    try:
        from infra2_sdk.storage import Postgres

        with Postgres(url=db_url, connect_timeout=3.0).connect(autocommit=True) as conn:
            conn.execute(
                "insert into ops.data_engine_boot_heartbeats (git_sha, image_digest) values (%s, %s)",
                (git_sha, image_digest),
            )
        return True
    except Exception as exc:  # noqa: BLE001 - boot heartbeat must fail soft on transient DB/migration issues
        print(f"warning: could not record data-engine boot heartbeat: {type(exc).__name__}", file=sys.stderr)
        return False


record_boot_heartbeat()
