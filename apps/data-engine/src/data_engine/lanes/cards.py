"""On-demand Xiaohongshu card materialization lane (#44)."""

from datetime import datetime
from typing import Any

import dagster as dg
from truealpha_contracts.universes import id_prefix_like
from truealpha_runtime.research_cards import CardKind

from data_engine import db
from data_engine.datahub.research_card_artifacts import (
    materialize_head_research_cards,
    materialize_single_research_card,
)
from data_engine.external_op import external_op
from data_engine.quality.nightly_verdicts import tick_from_config

CARD_MATERIALIZATION_JOB_NAME = "research_card_materialization_pipeline"


class CardMaterializationConfig(dg.Config):
    executed_at: str
    card_kind: str = "company"
    subject_key: str = "theme:large_model_value"
    convention: str = "historical_cagr"
    universe: str = "all"
    run_id: str | None = None


def _resolve_head_for_cards(connection: Any, *, universe: str, run_id: str | None) -> tuple[str, datetime] | None:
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
    prefix_like: str | None = None
    clean_u = (universe or "").strip().lower()
    if clean_u and clean_u != "all":
        try:
            prefix_like = id_prefix_like(clean_u)
        except Exception:  # noqa: BLE001
            prefix_like = None
    row = connection.execute(
        "select h.run_id, coalesce(c.cutoff, h.advanced_at) "
        "from mart.served_head h "
        "left join raw.capture_runs r on r.run_id = h.run_id "
        "left join raw.capture_campaigns c on c.campaign_id = r.campaign_id "
        "where h.run_id is not null "
        "and not starts_with(h.universe_id, 'universe:canary-') "
        "and (%s::text is null or h.universe_id like %s) "
        "order by h.advanced_at desc nulls last, h.sequence desc nulls last "
        "limit 1",
        (prefix_like, prefix_like),
    ).fetchone()
    if row and row[0] and row[1] is not None:
        return str(row[0]), row[1]
    return None


@external_op
def run_research_card_materialization_op(
    context: dg.OpExecutionContext,
    config: CardMaterializationConfig,
) -> dict[str, int]:
    fallback_cutoff = tick_from_config(config.executed_at)
    clean_subject = (config.subject_key or "").strip() or "theme:large_model_value"
    with db.connect() as connection:
        resolved = _resolve_head_for_cards(connection, universe=config.universe, run_id=config.run_id)
        if resolved is None:
            context.log.warning("research_card_materialization: no governed served head found")
            return {"written": 0, "model_glm": 0, "failed": 0, "skipped_existing": 0}
        target_run_id, target_cutoff = resolved
        effective_cutoff = target_cutoff or fallback_cutoff
        if clean_subject == "*":
            counts = materialize_head_research_cards(
                connection,
                run_id=target_run_id,
                cutoff=effective_cutoff,
                universe=config.universe,
                convention=config.convention,
            )
        else:
            kind = CardKind(config.card_kind)
            counts = materialize_single_research_card(
                connection,
                run_id=target_run_id,
                cutoff=effective_cutoff,
                card_kind=kind,
                subject_key=clean_subject,
                convention=config.convention,
                universe=config.universe,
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


defs = dg.Definitions(jobs=[research_card_materialization_pipeline_job])
