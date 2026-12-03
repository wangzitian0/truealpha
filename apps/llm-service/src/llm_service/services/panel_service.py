"""Panel domain services: universes, wide-panel input coverage, macro curve, and governed heads."""

from __future__ import annotations

import hashlib
from typing import Any

import psycopg
from pydantic import BaseModel, Field
from truealpha_contracts.environment_contract import EnvironmentContract, UnknownUniverse, load_environment_contract
from truealpha_contracts.strategy import ExclusionReason
from truealpha_contracts.universes import key_of_lane, keys, lane_name
from truealpha_runtime.access import AccessContext
from truealpha_runtime.issuer_modules_mart import ENTITY_DISPLAY_SQL
from truealpha_runtime.research_report_mart import (
    POINTER_HEAD_SQL,
    MetricNodeValueReport,
    MetricNodeValueUnavailable,
    PostgresMetricNodeValueRepository,
)
from truealpha_runtime.strategy_run import StrategyRunReport, StrategyRunUnavailable
from truealpha_runtime.strategy_run_postgres import PostgresStrategyRunRepository, read_strategy_provenance

from llm_service.config import settings
from llm_service.services._db import with_mart_readonly
from llm_service.services._mart import (
    DASHBOARD_STRATEGY_ID,
    EXCLUSION_LABELS,
    GPPE_VARIANT_KEYS,
    RANKING_PANEL_INPUT_KEYS,
    SERVED_HEAD_SQL,
    WIDE_PANEL_INPUT_KEYS,
    EntityDisplayItem,
    WidePanelCellDto,
    load_entity_display_items,
    load_entity_display_items_from_cursor,
    resolve_governed_head_run_id,
    served_run_predicate,
)
from llm_service.services._mart import (
    display_label as _display_label,
)
from llm_service.services._mart import (
    id_prefix_like_for_role as _id_prefix_like,
)
from llm_service.services._mart import (
    load_wide_panel_from_cursor as _load_wide_panel_from_cursor,
)

_EXCLUSION_LABELS = EXCLUSION_LABELS


def _resolve_head_freshness(
    contract: EnvironmentContract, raw_freshness: str | None, universe_id: str, environment: str | None
) -> str:
    try:
        if not contract.is_head_scheduled(universe_id, environment):
            return "manual"
    except LookupError:
        pass
    if raw_freshness in {"fresh", "stale", "manual"}:
        return raw_freshness
    return "unknown"


class MacroSeriesDto(BaseModel):
    series_id: str
    label: str
    unit: str
    source_id: str
    max_age_days: int
    latest: dict[str, Any] | None = None
    is_fresh: bool = False


class MacroPanelResponse(BaseModel):
    available: bool = True
    reason: str | None = None
    series: list[MacroSeriesDto] = Field(default_factory=list)
    months: list[dict[str, Any]] = Field(default_factory=list)


class UniverseOverviewResponse(BaseModel):
    heads: list[dict[str, Any]] = Field(default_factory=list)
    history: list[dict[str, Any]] = Field(default_factory=list)
    members: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)


class CoverageDecisionDto(BaseModel):
    issuer_id: str
    label: str
    cutoff_at: str
    outcome: str
    eligible: bool
    exclusion_reason: str | None = None
    exclusion_label: str | None = None
    trace_id: str


class PanelCoverageResponse(BaseModel):
    available: bool
    reason: str | None = None
    strategy_id: str = "large_model_value_v0"
    strategy_run_id: str | None = None
    governed: bool = False
    head_age_hours: float | None = None
    head_limit_hours: float | None = None
    head_freshness: str | None = None
    cutoff_at: str | None = None
    universe: str | None = None
    total_decisions: int = 0
    decisions: list[CoverageDecisionDto] = Field(default_factory=list)
    wide_panel: dict[str, dict[str, WidePanelCellDto]] = Field(default_factory=dict)
    display_map: dict[str, EntityDisplayItem] = Field(default_factory=dict)
    node_values_report: dict[str, Any] | None = None


def _load_wide_panel(
    node_keys: tuple[str, ...], *, database_url: str | None = None
) -> dict[str, dict[str, WidePanelCellDto]]:
    return with_mart_readonly(lambda cur: _load_wide_panel_from_cursor(cur, node_keys), database_url=database_url)


def metric_node_values(
    *,
    node_key: str,
    issuer_id: str | None = None,
    limit: int = 100,
    metric_node_repository: Any | None = None,
    database_url: str | None = None,
) -> MetricNodeValueReport | MetricNodeValueUnavailable:
    repo = metric_node_repository or PostgresMetricNodeValueRepository(
        database_url=database_url or settings.database_url
    )
    return repo.latest(node_key=node_key, issuer_id=issuer_id, limit=limit)


def load_macro_curve(*, database_url: str | None = None) -> MacroPanelResponse:
    status_sql = (
        "select series_id, label, unit, source_id, max_age_days, "
        "to_char(observation_date, 'YYYY-MM-DD') as observation_day, value::text as value, "
        "source, fetched_at, age_days, is_fresh from mart.macro_series_status order by series_id"
    )
    months_sql = (
        "select series_id, to_char(observation_date, 'YYYY-MM-DD') as observation_day, value::text as value "
        "from mart.macro_series_current "
        "where observation_date >= ((now() at time zone 'UTC')::date - interval '12 months')::date "
        "order by observation_date desc, series_id"
    )

    def _q(cur: Any) -> MacroPanelResponse:
        cur.execute(status_sql)
        status_rows = cur.fetchall()
        cur.execute(months_sql)
        month_rows = cur.fetchall()
        if not status_rows:
            return MacroPanelResponse(available=False, reason="No macro series configured")
        series = [
            MacroSeriesDto(
                series_id=str(r["series_id"]),
                label=str(r["label"]),
                unit=str(r["unit"]),
                source_id=str(r["source_id"]),
                max_age_days=int(r["max_age_days"]),
                is_fresh=bool(r["is_fresh"]),
                latest=(
                    None
                    if r.get("observation_day") is None
                    else {
                        "observation_date": str(r["observation_day"])[:10],
                        "value": str(r["value"]),
                        "source": str(r["source"]),
                        "fetched_at": r["fetched_at"].isoformat()
                        if hasattr(r["fetched_at"], "isoformat")
                        else str(r["fetched_at"]),
                        "age_days": int(r["age_days"]),
                    }
                ),
            )
            for r in status_rows
        ]
        months = [
            {
                "series_id": str(r["series_id"]),
                "observation_date": str(r["observation_day"])[:10],
                "value": str(r["value"]),
            }
            for r in month_rows
        ]
        return MacroPanelResponse(series=series, months=months)

    try:
        return with_mart_readonly(_q, database_url=database_url)
    except psycopg.errors.UndefinedTable:
        return MacroPanelResponse(available=False, reason="Macro mart views not yet migrated")


def load_universes_panel(*, database_url: str | None = None) -> UniverseOverviewResponse:
    def _q(cur: Any) -> UniverseOverviewResponse:
        cur.execute(
            """
            select kind, sequence, note, advanced_at::text as advanced_at,
                   universe_id, instrument_count, mapping_sha256
            from mart.universe_heads
            where kind = any(%s::text[])
            order by kind, sequence desc
            """,
            ([lane_name(k) for k in keys()],),
        )
        history = [dict(r) for r in cur.fetchall()]
        heads: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in history:
            kind = str(row["kind"])
            if kind not in seen:
                seen.add(kind)
                heads.append(row)
        members: dict[str, list[dict[str, Any]]] = {str(head["kind"]): [] for head in heads}
        if heads:
            ukey_to_kind = {key_of_lane(str(head["kind"])): str(head["kind"]) for head in heads}
            cur.execute(
                """
                select etf_symbol, ticker, company_name, cik, figi, market_cap::text as market_cap,
                       as_of::text as as_of, source, fetch_sha256
                from mart.universe_constituents
                where etf_symbol = any(%s::text[])
                order by etf_symbol, ticker
                """,
                (list(ukey_to_kind),),
            )
            for r in cur.fetchall():
                row_dict = dict(r)
                kind_name = ukey_to_kind.get(str(row_dict.pop("etf_symbol", "")))
                if kind_name is not None:
                    members[kind_name].append(row_dict)
        return UniverseOverviewResponse(heads=heads, history=history, members=members)

    return with_mart_readonly(_q, database_url=database_url)


def _normalize_coverage_universe(value: str | None) -> str:
    clean = (value or "").strip().lower()
    if not clean or clean == "all":
        return "all"
    contract = load_environment_contract()
    return clean if clean in contract.universes else "all"


def _matches_coverage_universe(universe_id: str | None, universe: str) -> bool:
    if universe == "all":
        return True
    if not universe_id:
        return False
    try:
        return load_environment_contract().universe_of_id(universe_id) == universe
    except UnknownUniverse:
        return False


def load_wide_panel_coverage(
    context: AccessContext,
    *,
    strategy_id: str = DASHBOARD_STRATEGY_ID,
    universe: str | None = None,
    cutoff: str | None = None,
    node_key: str | None = None,
    issuer_id: str | None = None,
    limit: int = 100,
    metric_node_repository: Any | None = None,
    database_url: str | None = None,
) -> PanelCoverageResponse:
    db_url = database_url or settings.database_url
    norm_universe = _normalize_coverage_universe(universe)
    node_report_dict: dict[str, Any] | None = None
    if node_key:
        node_report_dict = metric_node_values(
            node_key=node_key,
            issuer_id=issuer_id,
            limit=limit,
            metric_node_repository=metric_node_repository,
            database_url=database_url,
        ).model_dump(mode="json")

    repo = PostgresStrategyRunRepository(database_url=db_url)

    def _q(
        cur: Any,
    ) -> tuple[
        StrategyRunReport | StrategyRunUnavailable,
        dict[str, EntityDisplayItem],
        dict[str, dict[str, Any]],
        dict[str, dict[str, WidePanelCellDto]],
    ]:
        rep = repo.get_latest_from_cursor(
            cur,
            strategy_id=strategy_id,
            context=context,
            universe=norm_universe,
        )
        if isinstance(rep, StrategyRunUnavailable):
            return rep, {}, {}, {}
        d_map = load_entity_display_items_from_cursor(cur)
        # Read provenance only when filtering to a specific universe; universe='all' keeps all rows.
        p_map: dict[str, dict[str, Any]] = (
            read_strategy_provenance(cur, rep.strategy_run_id) if norm_universe != "all" and rep.strategy_run_id else {}
        )
        w_panel = _load_wide_panel_from_cursor(cur, WIDE_PANEL_INPUT_KEYS)
        return rep, d_map, p_map, w_panel

    report, display_map, prov_map, wide_panel = with_mart_readonly(_q, database_url=database_url)

    if isinstance(report, StrategyRunUnavailable):
        return PanelCoverageResponse(
            available=False,
            reason=report.reason,
            strategy_id=strategy_id,
            universe=norm_universe,
            node_values_report=node_report_dict,
        )
    target_cutoff = cutoff or max((d.cutoff_at.isoformat() for d in report.decisions), default=None)
    filtered = [
        d
        for d in report.decisions
        if (target_cutoff is None or d.cutoff_at.isoformat() == target_cutoff)
        and _matches_coverage_universe(prov_map.get(d.issuer_id, {}).get("universe_id"), norm_universe)
    ]
    ordered = sorted(filtered, key=lambda d: (0, d.rank, d.issuer_id) if d.rank is not None else (1, 0, d.issuer_id))

    decisions: list[CoverageDecisionDto] = []
    for d in ordered:
        excl = d.exclusion_reason.value if isinstance(d.exclusion_reason, ExclusionReason) else d.exclusion_reason
        trace_payload = f"{report.source}:{report.corpus_sha256[:12]}:{d.issuer_id}:{d.cutoff_at.isoformat()}"
        decisions.append(
            CoverageDecisionDto(
                issuer_id=d.issuer_id,
                label=_display_label(d.issuer_id, display_map),
                cutoff_at=d.cutoff_at.isoformat(),
                outcome=d.outcome.value,
                eligible=d.eligible,
                exclusion_reason=excl,
                exclusion_label=_EXCLUSION_LABELS.get(excl) if excl else None,
                trace_id=f"trace:{hashlib.sha256(trace_payload.encode()).hexdigest()[:16]}",
            )
        )
    return PanelCoverageResponse(
        available=True,
        strategy_id=report.strategy_id,
        strategy_run_id=report.strategy_run_id,
        governed=bool(getattr(report, "governed", False)),
        head_age_hours=getattr(report, "head_age_hours", None),
        head_limit_hours=getattr(report, "head_limit_hours", None),
        head_freshness=getattr(report, "head_freshness", None),
        cutoff_at=target_cutoff,
        universe=norm_universe,
        total_decisions=len(decisions),
        decisions=decisions,
        wide_panel=wide_panel,
        display_map=display_map,
        node_values_report=node_report_dict,
    )


__all__ = [
    "CoverageDecisionDto",
    "DASHBOARD_STRATEGY_ID",
    "ENTITY_DISPLAY_SQL",
    "EntityDisplayItem",
    "GPPE_VARIANT_KEYS",
    "MacroPanelResponse",
    "MacroSeriesDto",
    "MetricNodeValueReport",
    "MetricNodeValueUnavailable",
    "PanelCoverageResponse",
    "POINTER_HEAD_SQL",
    "RANKING_PANEL_INPUT_KEYS",
    "SERVED_HEAD_SQL",
    "UniverseOverviewResponse",
    "WIDE_PANEL_INPUT_KEYS",
    "WidePanelCellDto",
    "_display_label",
    "_id_prefix_like",
    "_load_wide_panel",
    "_resolve_head_freshness",
    "load_entity_display_items",
    "load_macro_curve",
    "load_universes_panel",
    "load_wide_panel_coverage",
    "metric_node_values",
    "resolve_governed_head_run_id",
    "served_run_predicate",
]
