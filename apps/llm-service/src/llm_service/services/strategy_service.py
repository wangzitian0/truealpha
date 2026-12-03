"""Strategy domain services: rankings, backtests, PEG conventions, and strategy-run projections."""

from __future__ import annotations

import hashlib
import inspect
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field
from truealpha_runtime.access import AccessContext
from truealpha_runtime.backtest_trigger import enqueue_backtest_trigger, prepare_backtest_trigger
from truealpha_runtime.strategy_run import StrategyRunReport, StrategyRunUnavailable
from truealpha_runtime.strategy_run_postgres import PostgresStrategyRunRepository, read_strategy_provenance

from llm_service.config import settings
from llm_service.services._db import with_app_runtime, with_mart_readonly
from llm_service.services._mart import (
    DASHBOARD_STRATEGY_ID,
    EXCLUSION_LABELS,
    GPPE_VARIANT_KEYS,
    RANKING_PANEL_INPUT_KEYS,
    DecisionProvenanceDto,
    EntityDisplayItem,
    StrategyDecisionItemDto,
    WidePanelCellDto,
    load_entity_display_items_from_cursor,
    matches_ranking_universe,
    normalize_peg_convention,
    normalize_ranking_universe,
    resolve_decision_availability,
)
from llm_service.services._mart import (
    display_label as _display_label,
)
from llm_service.services._mart import (
    load_wide_panel_from_cursor as _load_wide_panel_from_cursor,
)

_EXCLUSION_LABELS = EXCLUSION_LABELS


class RankingsResponse(BaseModel):
    available: bool = True
    reason: str | None = None
    strategy_id: str = DASHBOARD_STRATEGY_ID
    strategy_run_id: str | None = None
    governed: bool = False
    head_age_hours: float | None = None
    head_limit_hours: float | None = None
    head_freshness: str | None = None
    definition_version: str | None = None
    review_state: str | None = None
    cutoff_at: str | None = None
    universe: str = "all"
    convention: str = "historical_cagr"
    total: int = 0
    rows: list[StrategyDecisionItemDto] = Field(default_factory=list)
    display_map: dict[str, EntityDisplayItem] = Field(default_factory=dict)


class BacktestRunDto(BaseModel):
    run_id: str
    strategy_key: str
    strategy_version: str
    universe_id: str
    start_date: str
    end_date: str
    status: str
    cagr_monthly: Decimal | None = None
    sharpe_daily: Decimal | None = None
    max_dd_daily: Decimal | None = None
    vol_daily: Decimal | None = None
    turnover_monthly: Decimal | None = None
    calmar_daily: Decimal | None = None
    metrics_payload: dict[str, Any] = Field(default_factory=dict)
    error_message: str | None = None
    executed_at: str
    created_at: str
    definition_content_sha256: str | None = None
    price_basis: str | None = None
    claim_ceiling: str | None = None
    benchmark_rule: str | None = None
    benchmark_cagr: Decimal | None = None
    benchmark_max_dd: Decimal | None = None


class BacktestValuationDto(BaseModel):
    run_id: str
    resolution: str
    valuation_date: str
    cum_nav: Decimal
    drawdown: Decimal
    gross_exposure: Decimal
    cash_weight: Decimal
    benchmark_cum_nav: Decimal | None = None


class BacktestTradeDto(BaseModel):
    trade_id: int
    run_id: str
    trade_date: str
    symbol: str
    side: str
    shares: Decimal
    execution_price: Decimal
    trade_value: Decimal
    weight_before: Decimal
    weight_after: Decimal
    fee_paid: Decimal


class BacktestRunsResponse(BaseModel):
    runs: list[BacktestRunDto] = Field(default_factory=list)


class BacktestDetailResponse(BaseModel):
    run: BacktestRunDto
    valuations: list[BacktestValuationDto] = Field(default_factory=list)
    trades: list[BacktestTradeDto] = Field(default_factory=list)


class TriggerBacktestRequest(BaseModel):
    definition_resource: str | None = None
    custom_definition: dict[str, Any] | None = None
    release_manifest_id: str | None = Field(default=None, max_length=128)
    start_cutoff: str | None = None
    end_cutoff: str | None = None
    executed_at: str | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)


class TriggerBacktestResponse(BaseModel):
    request_id: int
    dedupe_key: str
    job_name: str = "nightly_backtest_pipeline"
    run_key: str
    executed_at: str
    custom_definition_sha256: str | None = None
    release_manifest_id: str | None = None
    exploratory: bool = False


def _decision_availability(decision: Any) -> str:
    has_metrics = (
        decision.tier is not None
        or decision.current_price_to_sales is not None
        or decision.current_price_to_gross_profit is not None
        or decision.capital_adjusted_labor_efficiency is not None
    )
    return resolve_decision_availability(
        getattr(decision, "availability_status", None),
        decision.outcome.value,
        has_metrics=has_metrics,
    )


def _decision_to_dto(
    decision: Any,
    *,
    source: str,
    corpus_sha256: str,
    display_map: dict[str, EntityDisplayItem],
    provenance_map: dict[str, dict[str, Any]],
    wide_panel: dict[str, dict[str, WidePanelCellDto]],
) -> StrategyDecisionItemDto:
    iid = decision.issuer_id
    prov_raw = provenance_map.get(iid, {})
    prov = DecisionProvenanceDto(
        operating_period_end=prov_raw.get("operating_period_end"),
        revenue_period_end=prov_raw.get("revenue_period_end"),
        shares_period_end=prov_raw.get("shares_period_end"),
        universe_id=prov_raw.get("universe_id"),
        universe_version=prov_raw.get("universe_version"),
        universe_sha256=prov_raw.get("universe_sha256"),
        gppe_definition_sha256=prov_raw.get("gppe_definition_sha256"),
        tier_definition_sha256=prov_raw.get("tier_definition_sha256"),
    )
    panel = wide_panel.get(iid, {})
    avail = _decision_availability(decision)
    excl = decision.exclusion_reason.value if hasattr(decision.exclusion_reason, "value") else decision.exclusion_reason
    cur_pgp = getattr(decision, "current_price_to_gross_profit", None)
    tgt_pgp = getattr(decision, "target_price_to_gross_profit", None)
    basis = (
        "price_to_gross_profit"
        if cur_pgp is not None or tgt_pgp is not None
        else (
            "price_to_sales"
            if decision.current_price_to_sales is not None or decision.target_price_to_sales is not None
            else None
        )
    )
    cur_mult = cur_pgp if basis == "price_to_gross_profit" else decision.current_price_to_sales
    tgt_mult = tgt_pgp if basis == "price_to_gross_profit" else decision.target_price_to_sales
    trace_payload = f"{source}:{corpus_sha256[:12]}:{iid}:{decision.cutoff_at.isoformat()}"
    trace_id = f"trace:{hashlib.sha256(trace_payload.encode()).hexdigest()[:16]}"
    active_metric = decision.labor_efficiency_metric or "gppe_uniform_charge_v0"
    gppe_variants: dict[str, WidePanelCellDto | None] = {k: panel.get(k) for k in GPPE_VARIANT_KEYS}
    if (
        active_metric in GPPE_VARIANT_KEYS
        and gppe_variants.get(active_metric) is None
        and decision.capital_adjusted_labor_efficiency is not None
    ):
        gppe_variants[active_metric] = WidePanelCellDto(
            node_key=active_metric,
            period=prov.operating_period_end,
            value=str(decision.capital_adjusted_labor_efficiency),
            confidence=str(decision.confidence) if decision.confidence is not None else None,
            availability=avail,
        )
    panel_inputs: dict[str, WidePanelCellDto | None] = {k: panel.get(k) for k in RANKING_PANEL_INPUT_KEYS}
    return StrategyDecisionItemDto(
        issuer_id=iid,
        label=_display_label(iid, display_map),
        cutoff_at=decision.cutoff_at.isoformat(),
        outcome=decision.outcome.value,
        eligible=decision.eligible,
        tier=decision.tier,
        capital_adjusted_labor_efficiency=(
            str(decision.capital_adjusted_labor_efficiency)
            if decision.capital_adjusted_labor_efficiency is not None
            else None
        ),
        labor_efficiency_metric=decision.labor_efficiency_metric,
        current_price_to_sales=str(decision.current_price_to_sales)
        if decision.current_price_to_sales is not None
        else None,
        target_price_to_sales=str(decision.target_price_to_sales)
        if decision.target_price_to_sales is not None
        else None,
        current_price_to_gross_profit=str(cur_pgp) if cur_pgp is not None else None,
        target_price_to_gross_profit=str(tgt_pgp) if tgt_pgp is not None else None,
        valuation_basis=basis,
        current_multiple=str(cur_mult) if cur_mult is not None else None,
        target_multiple=str(tgt_mult) if tgt_mult is not None else None,
        valuation_gap=str(decision.valuation_gap) if decision.valuation_gap is not None else None,
        confidence=str(decision.confidence) if decision.confidence is not None else None,
        exclusion_reason=excl,
        exclusion_label=_EXCLUSION_LABELS.get(excl) if excl else None,
        rank=decision.rank,
        target_weight=str(decision.target_weight) if decision.target_weight is not None else None,
        peg=str(decision.peg) if getattr(decision, "peg", None) is not None else None,
        peg_rank=getattr(decision, "peg_rank", None),
        availability=avail,
        source_evidence_status=getattr(decision, "source_evidence_status", None),
        peg_reason_codes=[str(c) for c in (getattr(decision, "peg_reason_codes", None) or ())],
        trace_id=trace_id,
        gppe_variants=gppe_variants,
        panel_inputs=panel_inputs,
        provenance=prov,
    )


def _load_strategy_provenance(
    strategy_run_id: str | None, *, database_url: str | None = None
) -> dict[str, dict[str, Any]]:
    if not strategy_run_id:
        return {}
    return with_mart_readonly(lambda cur: read_strategy_provenance(cur, strategy_run_id), database_url=database_url)


def call_strategy_repository(
    repo: Any,
    *,
    strategy_id: str,
    context: AccessContext,
    universe: str | None = None,
    convention: str | None = None,
) -> StrategyRunReport | StrategyRunUnavailable:
    params = inspect.signature(repo.get_latest).parameters
    kwargs: dict[str, Any] = {"strategy_id": strategy_id, "context": context}
    if "universe" in params:
        kwargs["universe"] = universe
    if "convention" in params:
        kwargs["convention"] = convention
    return repo.get_latest(**kwargs)


def _load_strategy_report(
    context: AccessContext,
    *,
    strategy_id: str = DASHBOARD_STRATEGY_ID,
    universe: str | None = None,
    convention: str | None = None,
    database_url: str | None = None,
) -> StrategyRunReport | StrategyRunUnavailable:
    repo = PostgresStrategyRunRepository(database_url=database_url or settings.database_url)
    return call_strategy_repository(
        repo, strategy_id=strategy_id, context=context, universe=universe, convention=convention
    )


def get_rankings(
    context: AccessContext,
    *,
    strategy_id: str = DASHBOARD_STRATEGY_ID,
    universe: str | None = "all",
    cutoff: str | None = None,
    convention: str | None = None,
    limit: int = 1000,
    database_url: str | None = None,
) -> RankingsResponse:
    norm_universe = "all" if universe is None else (normalize_ranking_universe(universe) or "all")
    norm_convention = normalize_peg_convention(convention)
    repo = PostgresStrategyRunRepository(database_url=database_url or settings.database_url)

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
            convention=norm_convention,
        )
        if isinstance(rep, StrategyRunUnavailable):
            return rep, {}, {}, {}
        d_map = load_entity_display_items_from_cursor(cur)
        p_map = read_strategy_provenance(cur, rep.strategy_run_id) if rep.strategy_run_id else {}
        w_panel = _load_wide_panel_from_cursor(cur, GPPE_VARIANT_KEYS + RANKING_PANEL_INPUT_KEYS)
        return rep, d_map, p_map, w_panel

    report, display_map, prov_map, wide_panel = with_mart_readonly(_q, database_url=database_url)

    if isinstance(report, StrategyRunUnavailable):
        return RankingsResponse(
            available=False,
            reason=report.reason,
            strategy_id=strategy_id,
            universe=norm_universe,
            convention=norm_convention,
        )
    target_cutoff = cutoff or max((d.cutoff_at.isoformat() for d in report.decisions), default=None)
    filtered = [
        d
        for d in report.decisions
        if (target_cutoff is None or d.cutoff_at.isoformat() == target_cutoff)
        and matches_ranking_universe(prov_map.get(d.issuer_id, {}).get("universe_id"), norm_universe)
    ]
    ordered = sorted(filtered, key=lambda d: (0, d.rank, d.issuer_id) if d.rank is not None else (1, 0, d.issuer_id))
    items = [
        _decision_to_dto(
            d,
            source=report.source,
            corpus_sha256=report.corpus_sha256,
            display_map=display_map,
            provenance_map=prov_map,
            wide_panel=wide_panel,
        )
        for d in ordered
    ]
    return RankingsResponse(
        available=True,
        strategy_id=report.strategy_id,
        strategy_run_id=report.strategy_run_id,
        governed=bool(getattr(report, "governed", False)),
        head_age_hours=getattr(report, "head_age_hours", None),
        head_limit_hours=getattr(report, "head_limit_hours", None),
        head_freshness=getattr(report, "head_freshness", None),
        definition_version=report.definition.version if report.definition else None,
        review_state=report.definition.review_state if report.definition else None,
        cutoff_at=target_cutoff,
        universe=norm_universe,
        convention=norm_convention,
        total=len(items),
        rows=items[:limit],
        display_map=display_map,
    )


_BACKTEST_RUN_SELECT = """
  select run_id, strategy_key, strategy_version, universe_id,
         start_date::text, end_date::text, status,
         cagr_monthly, sharpe_daily, max_dd_daily, vol_daily, turnover_monthly, calmar_daily,
         coalesce(metrics_payload, '{}'::jsonb) as metrics_payload, error_message,
         executed_at::text, created_at::text,
         definition_content_sha256, price_basis, claim_ceiling,
         benchmark_rule, benchmark_cagr, benchmark_max_dd
  from mart.backtest_runs
"""


def list_backtest_runs(
    *, limit: int = 20, strategy_key: str | None = None, database_url: str | None = None
) -> BacktestRunsResponse:
    def _q(cur: Any) -> BacktestRunsResponse:
        if strategy_key:
            cur.execute(
                f"{_BACKTEST_RUN_SELECT} where strategy_key = %s order by created_at desc limit %s",
                (strategy_key, limit),
            )
        else:
            cur.execute(f"{_BACKTEST_RUN_SELECT} order by created_at desc limit %s", (limit,))
        return BacktestRunsResponse(runs=[BacktestRunDto(**dict(r)) for r in cur.fetchall()])

    return with_mart_readonly(_q, database_url=database_url)


def get_backtest_detail(run_id: str, *, database_url: str | None = None) -> BacktestDetailResponse | None:
    def _q(cur: Any) -> BacktestDetailResponse | None:
        cur.execute(f"{_BACKTEST_RUN_SELECT} where run_id = %s", (run_id,))
        row = cur.fetchone()
        if row is None:
            return None
        cur.execute(
            """
            select run_id, resolution, valuation_date::text,
                   cum_nav, drawdown, gross_exposure,
                   cash_weight, benchmark_cum_nav
            from mart.backtest_valuations
            where run_id = %s
            order by valuation_date asc
            """,
            (run_id,),
        )
        vals = [BacktestValuationDto(**dict(r)) for r in cur.fetchall()]
        cur.execute(
            """
            select trade_id, run_id, trade_date::text, symbol, side,
                   shares, execution_price, trade_value,
                   weight_before, weight_after, fee_paid
            from mart.backtest_trades
            where run_id = %s
            order by trade_date asc, trade_id asc
            limit 200
            """,
            (run_id,),
        )
        trades = [BacktestTradeDto(**dict(r)) for r in cur.fetchall()]
        return BacktestDetailResponse(run=BacktestRunDto(**dict(row)), valuations=vals, trades=trades)

    return with_mart_readonly(_q, database_url=database_url)


def trigger_backtest_run(
    principal_id: str,
    req: TriggerBacktestRequest | None = None,
    *,
    database_url: str | None = None,
) -> TriggerBacktestResponse:
    """Queue a governed nightly backtest execution via `ops.pipeline_trigger_requests`."""
    payload = req or TriggerBacktestRequest()
    prepared = prepare_backtest_trigger(
        definition_resource=payload.definition_resource,
        custom_definition=payload.custom_definition,
        release_manifest_id=payload.release_manifest_id,
        start_cutoff=payload.start_cutoff,
        end_cutoff=payload.end_cutoff,
        executed_at=payload.executed_at,
        idempotency_key=payload.idempotency_key,
    )
    req_id = with_app_runtime(
        lambda cur: enqueue_backtest_trigger(cur, principal_id=principal_id, prepared=prepared),
        database_url=database_url,
    )
    return TriggerBacktestResponse(
        request_id=req_id,
        dedupe_key=prepared.dedupe_key,
        job_name="nightly_backtest_pipeline",
        run_key=prepared.run_key,
        executed_at=prepared.executed_iso,
        custom_definition_sha256=prepared.custom_definition_sha256,
        release_manifest_id=prepared.release_manifest_id,
        exploratory=prepared.exploratory,
    )


def backtest_run_limitations(run: dict[str, Any]) -> list[str]:
    payload = run.get("metrics_payload")
    stored = payload.get("limitations") if isinstance(payload, dict) else None
    return [str(item) for item in stored] if isinstance(stored, list) else []


__all__ = [
    "BacktestDetailResponse",
    "BacktestRunDto",
    "BacktestRunsResponse",
    "BacktestTradeDto",
    "BacktestValuationDto",
    "DASHBOARD_STRATEGY_ID",
    "DecisionProvenanceDto",
    "RankingsResponse",
    "StrategyDecisionItemDto",
    "TriggerBacktestRequest",
    "TriggerBacktestResponse",
    "backtest_run_limitations",
    "call_strategy_repository",
    "get_backtest_detail",
    "get_rankings",
    "list_backtest_runs",
    "matches_ranking_universe",
    "normalize_peg_convention",
    "normalize_ranking_universe",
    "resolve_decision_availability",
    "trigger_backtest_run",
]
