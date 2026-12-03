"""Governed uncertainty-deepening lane (#1994)."""

from decimal import Decimal

import dagster as dg
from truealpha_contracts.confidence_bands import confidence_band_thresholds
from truealpha_contracts.environment_contract import load_environment_contract

from data_engine import db
from data_engine.config import settings
from data_engine.datahub.standards.deepening import run_uncertainty_deepening
from data_engine.environment_universes import contract_schedule_status
from data_engine.external_op import external_op
from data_engine.quality.nightly_verdicts import TICK_TAG, tick_from_config

DEEPENING_JOB_NAME = "deepen_uncertain_cells_pipeline"
DEEPENING_CRON = load_environment_contract().lane_cron("deepen_uncertain_cells_schedule")
_DEFAULT_CONFIDENCE_THRESHOLD = str(confidence_band_thresholds()[1])


class DeepeningConfig(dg.Config):
    executed_at: str
    universe: str = "topt"
    max_cells: int = 8
    token_budget: int = 200_000
    confidence_threshold: str = _DEFAULT_CONFIDENCE_THRESHOLD


@external_op
def run_deepen_uncertain_cells_op(context: dg.OpExecutionContext, config: DeepeningConfig) -> dict[str, int]:
    cutoff = tick_from_config(config.executed_at)
    with db.connect() as connection:
        report = run_uncertainty_deepening(
            connection,
            universe=config.universe,
            cutoff=cutoff,
            confidence_threshold=Decimal(config.confidence_threshold),
            max_cells=config.max_cells,
            token_budget=config.token_budget,
            log=context.log.info,
        )
        connection.commit()
    summary = {
        "candidates": report.candidates,
        "resolved": report.resolved,
        "deferred": report.deferred,
        "tokens_used": report.tokens_used,
    }
    context.add_output_metadata(summary)
    return summary


@dg.job(name=DEEPENING_JOB_NAME)
def deepen_uncertain_cells_pipeline_job() -> None:
    run_deepen_uncertain_cells_op()


def _build_schedule(environment: str = settings.environment) -> dg.ScheduleDefinition:
    @dg.schedule(
        name="deepen_uncertain_cells_schedule",
        job=deepen_uncertain_cells_pipeline_job,
        cron_schedule=DEEPENING_CRON,
        execution_timezone="UTC",
        default_status=contract_schedule_status(environment),
    )
    def deepen_uncertain_cells_schedule(context: dg.ScheduleEvaluationContext) -> dg.RunRequest:
        tick = context.scheduled_execution_time.isoformat()
        return dg.RunRequest(
            run_key=tick,
            tags={TICK_TAG: tick},
            run_config={"ops": {"run_deepen_uncertain_cells_op": {"config": {"executed_at": tick}}}},
        )

    return deepen_uncertain_cells_schedule


deepen_uncertain_cells_schedule = _build_schedule(settings.environment)


def build_definitions(environment: str = settings.environment) -> dg.Definitions:
    sched = deepen_uncertain_cells_schedule if environment == settings.environment else _build_schedule(environment)
    return dg.Definitions(jobs=[deepen_uncertain_cells_pipeline_job], schedules=[sched])


defs = build_definitions()
