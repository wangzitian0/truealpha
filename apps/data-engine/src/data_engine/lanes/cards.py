"""On-demand & scheduled Xiaohongshu card materialization lane (#44, #2056)."""

import json
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any

import dagster as dg
from truealpha_contracts.environment_contract import load_environment_contract
from truealpha_contracts.universes import id_prefix_like
from truealpha_runtime.research_cards import CardKind

from data_engine import db
from data_engine.config import settings
from data_engine.datahub.research_card_artifacts import (
    fallback_existing_count,
    materialize_head_research_cards,
    materialize_single_research_card,
)
from data_engine.environment_universes import contract_schedule_status, scheduled_universe_names
from data_engine.external_op import external_op
from data_engine.quality.nightly_verdicts import tick_from_config, verdict
from data_engine.run_launcher import BACKLOG_RUN_TAG

CARD_MATERIALIZATION_JOB_NAME = "research_card_materialization_pipeline"
RESEARCH_CARDS_VERDICT = "research_cards"
NIGHTLY_VERDICTS: tuple[str, ...] = (RESEARCH_CARDS_VERDICT,)
RESEARCH_CARDS_CRON = load_environment_contract().lane_cron("research_cards_schedule")
XHS_CARD_FAILURE_RATE_CEILING = 0.10
RESEARCH_CARDS_HEAD_SENSOR_NAME = "research_cards_head_sensor"
RESEARCH_CARDS_HEAD_SENSOR_INTERVAL_SECONDS = 300


class CardMaterializationConfig(dg.Config):
    executed_at: str
    card_kind: str = "company"
    subject_key: str = "theme:large_model_value"
    convention: str = "historical_cagr"
    universe: str = "all"
    run_id: str | None = None


def _universe_key(universe: str) -> str | None:
    """The contract key that a universe key or lane name stands for, or None for any universe.

    An unknown name raises `UnknownUniverse`: it must not fall back to the newest head of any universe.
    """
    clean = (universe or "").strip().lower()
    if clean in ("", "all"):
        return None
    contract = load_environment_contract()
    return clean if clean in contract.universes else contract.universe_of_lane(clean)


def _resolve_head_for_cards(connection: Any, *, universe: str, run_id: str | None) -> tuple[str, datetime] | None:
    key = _universe_key(universe)
    if run_id:
        row = connection.execute(
            "select r.run_id, c.cutoff "
            "from raw.capture_runs r "
            "join raw.capture_campaigns c using (campaign_id) "
            "where r.run_id = %s",
            (run_id,),
        ).fetchone()
        if row and row[0] and row[1] is not None:
            return str(row[0]), row[1]
        return None
    prefix_like = None if key is None else id_prefix_like(key)
    row = connection.execute(
        "select h.run_id, coalesce(c.cutoff, h.advanced_at) "
        "from mart.served_head h "
        "join mart.served_artifact sa on sa.artifact_key = h.artifact_key "
        "left join raw.capture_runs r on r.run_id = h.run_id "
        "left join raw.capture_campaigns c on c.campaign_id = r.campaign_id "
        "where h.run_id is not null "
        "and sa.served_to = 'consumers' "
        "and (%s::text is null or h.universe_id like %s) "
        "order by h.advanced_at desc nulls last, h.sequence desc nulls last "
        "limit 1",
        (prefix_like, prefix_like),
    ).fetchone()
    if row and row[0] and row[1] is not None:
        return str(row[0]), row[1]
    return None


def _resolve_card_universes(configured: str) -> tuple[str, ...]:
    """Return ordered universe lane names to materialize sequentially in one card run."""
    clean = (configured or "").strip()
    if not clean or clean.lower() == "scheduled":
        return scheduled_universe_names() or ("all",)
    if "," in clean:
        parts = tuple(part.strip() for part in clean.split(",") if part.strip())
        return parts or ("all",)
    return (clean,)


@external_op
def run_research_card_materialization_op(
    context: dg.OpExecutionContext,
    config: CardMaterializationConfig,
) -> dict[str, int]:
    fallback_cutoff = tick_from_config(config.executed_at)
    clean_subject = (config.subject_key or "").strip() or "theme:large_model_value"
    target_universes = _resolve_card_universes(config.universe)
    # The verdict speaks for every scheduled universe. A run of fewer (or of one pinned run_id)
    # records a failure, never a pass or pending over the failure of a universe it did not read.
    covers_every_universe = not config.run_id and {_universe_key(u) for u in scheduled_universe_names()} <= {
        _universe_key(u) for u in target_universes
    }
    verdict_cm = (
        verdict(
            RESEARCH_CARDS_VERDICT,
            registered=NIGHTLY_VERDICTS,
            run_id=context.run_id,
            tick=fallback_cutoff,
            red_only=not covers_every_universe,
        )
        if clean_subject == "*"
        else nullcontext(None)
    )
    total_counts: dict[str, int] = {"written": 0, "model_glm": 0, "failed": 0, "skipped_existing": 0}
    capacity_limited = 0
    resolved_runs: list[str] = []
    seen_runs: set[str] = set()
    fallback_cards = 0
    with verdict_cm as outcome, db.connect() as connection:
        if clean_subject == "*":
            for target_universe in target_universes:
                resolved = _resolve_head_for_cards(connection, universe=target_universe, run_id=config.run_id)
                if resolved is None:
                    context.log.warning(
                        "research_card_materialization: no governed served head found for %s",
                        target_universe,
                    )
                    continue
                target_run_id, target_cutoff = resolved
                if config.run_id and target_run_id in seen_runs:
                    continue
                effective_cutoff = target_cutoff or fallback_cutoff
                resolved_runs.append(target_run_id)
                counts = materialize_head_research_cards(
                    connection,
                    run_id=target_run_id,
                    cutoff=effective_cutoff,
                    universe=target_universe,
                    convention=config.convention,
                )
                if target_run_id not in seen_runs:
                    seen_runs.add(target_run_id)
                    fallback_cards += int(fallback_existing_count(connection, run_id=target_run_id) or 0)
                connection.commit()
                for key in total_counts:
                    total_counts[key] += int(counts.get(key, 0))
                capacity_limited += int(counts.get("capacity_limited", 0))
            if not resolved_runs:
                if outcome is not None:
                    outcome.pending = True
                    outcome.summary = "no governed served head"
                return total_counts
            if outcome is not None:
                w = total_counts["written"]
                m = total_counts["model_glm"]
                s = total_counts["skipped_existing"]
                f = total_counts["failed"]
                total = w + s + f
                fallback_note = f", legacy_fallback={fallback_cards}" if fallback_cards > 0 else ""
                run_label = resolved_runs[0] if len(resolved_runs) == 1 else f"{len(resolved_runs)} heads"
                if f == 0 and capacity_limited > 0:
                    outcome.pending = True
                    outcome.summary = (
                        f"pending: capacity-limited={capacity_limited}, written={w}, model_glm={m}, "
                        f"skipped={s}{fallback_note}"
                    )
                elif f > 0 and (w + s) == 0:
                    outcome.failed = True
                    outcome.summary = (
                        f"written={w}, model_glm={m}, skipped={s}, failed={f}{fallback_note} for {run_label}"
                    )
                elif total > 0 and (f / total) > XHS_CARD_FAILURE_RATE_CEILING:
                    outcome.failed = True
                    outcome.summary = (
                        f"failure rate {f}/{total} ({f * 100.0 / total:.1f}% > "
                        f"{XHS_CARD_FAILURE_RATE_CEILING * 100.0:.1f}%), written={w}, model_glm={m}, "
                        f"skipped={s}{fallback_note}"
                    )
                else:
                    outcome.summary = f"written={w}, model_glm={m}, skipped={s}, failed={f}{fallback_note}"
            counts = total_counts
            target_run_id = resolved_runs[-1]
        else:
            target_universe = target_universes[0]
            resolved = _resolve_head_for_cards(connection, universe=target_universe, run_id=config.run_id)
            if resolved is None:
                context.log.warning("research_card_materialization: no governed served head found")
                return total_counts
            target_run_id, target_cutoff = resolved
            effective_cutoff = target_cutoff or fallback_cutoff
            kind = CardKind(config.card_kind)
            counts = materialize_single_research_card(
                connection,
                run_id=target_run_id,
                cutoff=effective_cutoff,
                card_kind=kind,
                subject_key=clean_subject,
                convention=config.convention,
                universe=target_universe,
            )
            connection.commit()
    context.log.info(
        "research_card_materialization (%s %s @ %s): %s",
        config.card_kind,
        clean_subject,
        target_run_id,
        counts,
    )
    return counts


@dg.job(name=CARD_MATERIALIZATION_JOB_NAME)
def research_card_materialization_pipeline_job() -> None:
    run_research_card_materialization_op()


def _build_research_cards_schedule(environment: str = settings.environment) -> dg.ScheduleDefinition:
    @dg.schedule(
        name="research_cards_schedule",
        job=research_card_materialization_pipeline_job,
        cron_schedule=RESEARCH_CARDS_CRON,
        execution_timezone="UTC",
        default_status=contract_schedule_status(environment),
    )
    def _schedule(context: dg.ScheduleEvaluationContext) -> list[dg.RunRequest]:
        tick = context.scheduled_execution_time.isoformat()
        universes = (
            scheduled_universe_names() if environment == settings.environment else scheduled_universe_names(environment)
        )
        if not universes:
            return []
        return [
            dg.RunRequest(
                run_key=f"research-cards:{tick}",
                run_config=dg.RunConfig(
                    ops={
                        "run_research_card_materialization_op": CardMaterializationConfig(
                            executed_at=tick,
                            subject_key="*",
                            universe=",".join(universes),
                        )
                    }
                ),
            )
        ]

    return _schedule


research_cards_schedule = _build_research_cards_schedule(settings.environment)


def _build_research_cards_head_sensor(environment: str = settings.environment) -> dg.SensorDefinition:
    """Request cards when a scheduled universe's consumer served head changes, once per head.

    The library lists only the cards of the served head, so a new head has none until this runs.
    `research_cards_schedule` is the backstop for a run that fails.
    """

    @dg.sensor(
        name=RESEARCH_CARDS_HEAD_SENSOR_NAME,
        job=research_card_materialization_pipeline_job,
        minimum_interval_seconds=RESEARCH_CARDS_HEAD_SENSOR_INTERVAL_SECONDS,
        default_status=(
            dg.DefaultSensorStatus.RUNNING
            if contract_schedule_status(environment) == dg.DefaultScheduleStatus.RUNNING
            else dg.DefaultSensorStatus.STOPPED
        ),
    )
    def _sensor(context: dg.SensorEvaluationContext):
        followed: dict[str, str] = json.loads(context.cursor or "{}")
        executed_at = datetime.now(UTC).replace(microsecond=0).isoformat()
        universes = (
            scheduled_universe_names() if environment == settings.environment else scheduled_universe_names(environment)
        )
        requests: list[dg.RunRequest] = []
        with db.connect() as connection:
            for universe in universes:
                head = _resolve_head_for_cards(connection, universe=universe, run_id=None)
                if head is None or followed.get(universe) == head[0]:
                    continue
                run_id = followed[universe] = head[0]
                requests.append(
                    dg.RunRequest(
                        run_key=f"research-cards:head:{universe}:{run_id}",
                        # Held only while the checks of a new deployment run (infra2#2545).
                        tags={BACKLOG_RUN_TAG: "true"},
                        run_config=dg.RunConfig(
                            ops={
                                "run_research_card_materialization_op": CardMaterializationConfig(
                                    executed_at=executed_at,
                                    subject_key="*",
                                    universe=universe,
                                    run_id=run_id,
                                )
                            }
                        ),
                    )
                )
        context.update_cursor(json.dumps(followed, sort_keys=True))
        if not requests:
            yield dg.SkipReason("no scheduled universe has a new consumer head")
            return
        yield from requests

    return _sensor


research_cards_head_sensor = _build_research_cards_head_sensor(settings.environment)


def build_definitions(environment: str = settings.environment) -> dg.Definitions:
    if environment == settings.environment:
        schedule, sensor = research_cards_schedule, research_cards_head_sensor
    else:
        schedule = _build_research_cards_schedule(environment)
        sensor = _build_research_cards_head_sensor(environment)
    return dg.Definitions(jobs=[research_card_materialization_pipeline_job], schedules=[schedule], sensors=[sensor])


defs = build_definitions()
