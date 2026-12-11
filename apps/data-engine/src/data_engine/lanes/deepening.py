"""Governed uncertainty-deepening lane (#1994)."""

from decimal import Decimal

import dagster as dg
from truealpha_contracts.confidence_bands import confidence_band_thresholds
from truealpha_contracts.environment_contract import load_environment_contract
from truealpha_contracts.universes import lane_name

from data_engine import db
from data_engine.config import settings
from data_engine.datahub.standards.deepening import run_uncertainty_deepening
from data_engine.environment_universes import contract_schedule_status, scheduled_universe_names
from data_engine.external_op import external_op
from data_engine.quality.nightly_verdicts import TICK_TAG, tick_from_config

DEEPENING_JOB_NAME = "deepen_uncertain_cells_pipeline"
DEEPENING_CRON = load_environment_contract().lane_cron("deepen_uncertain_cells_schedule")
DEFAULT_DEEPENING_UNIVERSES: tuple[str, ...] = ("topt", "qqq")
_DEFAULT_CONFIDENCE_THRESHOLD = str(confidence_band_thresholds()[1])


def resolve_deepening_universes(configured: str) -> tuple[str, ...]:
    """Return sequential universe lane names for a single deepening run."""
    if configured.strip():
        return tuple(part.strip() for part in configured.split(",") if part.strip())
    scheduled = scheduled_universe_names()
    selected = tuple(
        name
        for name in scheduled
        if name in DEFAULT_DEEPENING_UNIVERSES or name.removeprefix("universe-list:") in DEFAULT_DEEPENING_UNIVERSES
    )
    if selected:
        return selected
    return tuple(lane_name(key) for key in DEFAULT_DEEPENING_UNIVERSES)


class DeepeningConfig(dg.Config):
    executed_at: str
    universe: str = ""
    max_cells: int = 8
    token_budget: int = 200_000
    confidence_threshold: str = _DEFAULT_CONFIDENCE_THRESHOLD


@external_op
def run_deepen_uncertain_cells_op(context: dg.OpExecutionContext, config: DeepeningConfig) -> dict[str, int]:
    cutoff = tick_from_config(config.executed_at)
    universes = resolve_deepening_universes(config.universe)
    remaining_budget = max(0, config.token_budget)
    totals = {"candidates": 0, "resolved": 0, "deferred": 0, "tokens_used": 0}
    with db.connect() as connection:
        for universe in universes:
            if remaining_budget <= 0:
                break
            report = run_uncertainty_deepening(
                connection,
                universe=universe,
                cutoff=cutoff,
                confidence_threshold=Decimal(config.confidence_threshold),
                max_cells=config.max_cells,
                token_budget=remaining_budget,
                log=context.log.info,
            )
            connection.commit()
            totals["candidates"] += report.candidates
            totals["resolved"] += report.resolved
            totals["deferred"] += report.deferred
            totals["tokens_used"] += report.tokens_used
            remaining_budget = max(0, remaining_budget - report.tokens_used)
    context.add_output_metadata(totals)
    return totals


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
