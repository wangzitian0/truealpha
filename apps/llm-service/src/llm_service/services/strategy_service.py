"""Strategy domain services: rankings, backtests, PEG conventions, and strategy-run projections."""

from __future__ import annotations

import hashlib
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel, Field
from truealpha_contracts.metrics import resolve_factor_catalog_entry
from truealpha_runtime.access import AccessContext
from truealpha_runtime.backtest_trigger import enqueue_backtest_trigger, prepare_backtest_trigger
from truealpha_runtime.strategy_run import StrategyRunReport, StrategyRunUnavailable
from truealpha_runtime.strategy_run_postgres import (
    PostgresStrategyRunRepository,
    read_strategy_provenance,
    read_strategy_universe_map,
)

from llm_service.config import settings
from llm_service.services._db import with_app_runtime, with_mart_readonly
from llm_service.services._mart import (
    DASHBOARD_STRATEGY_ID,
    EXCLUSION_LABELS,
    GPPE_VARIANT_KEYS,
    PEG_CONVENTION_DISPLAY_LABELS,
    PEG_PANEL_KEYS,
    RANKING_PANEL_INPUT_KEYS,
    DecisionProvenanceDto,
    EntityDisplayItem,
    FactorCategoryGroupDto,
    HeadFreshnessMixin,
    PegConventionCellDto,
    StrategyDecisionItemDto,
    WidePanelCellDto,
    build_factor_catalog_groups,
    load_available_metric_nodes_from_cursor,
    load_entity_display_items_from_cursor,
    load_wide_panel_from_cursor,
    matches_ranking_universe,
    normalize_peg_convention,
    normalize_ranking_universe,
    public_display_map,
    resolve_decision_availability,
)
from llm_service.services._mart import (
    display_label as _display_label,
)

_EXCLUSION_LABELS = EXCLUSION_LABELS


class RankingsResponse(HeadFreshnessMixin):
    available: bool = True
    reason: str | None = None
    strategy_id: str = DASHBOARD_STRATEGY_ID
    strategy_run_id: str | None = None
    definition_version: str | None = None
    review_state: str | None = None
    universe: str = "all"
    convention: str = "historical_cagr"
    factor_key: str = "strategy_rank"
    factor_label: str = "Strategy Rank (Valuation Gap)"
    factor_value_kind: str = "count"
    sort_dir: str = "asc"
    query: str = ""
    offset: int = 0
    limit: int = 1000
    total: int = 0
    rows: list[StrategyDecisionItemDto] = Field(default_factory=list)
    display_map: dict[str, EntityDisplayItem] = Field(default_factory=dict)
    factor_catalog: list[FactorCategoryGroupDto] = Field(default_factory=list)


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


_DECISION_FACTOR_KEYS = frozenset(
    {
        "rank",
        "strategy_rank",
        "valuation_gap",
        "current_multiple",
        "target_multiple",
        "target_weight",
        "price_to_sales",
        "price_to_gross_profit",
        "capital_adjusted_labor_efficiency",
        "confidence",
        "peg",
        "peg_rank",
    }
)


def _to_decimal(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, Decimal):
        return val if val.is_finite() else None
    try:
        dec = Decimal(str(val))
        return dec if dec.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _decision_factor_raw_value(decision: Any, factor_key: str) -> Any:
    if factor_key in {"rank", "strategy_rank"}:
        return getattr(decision, "rank", None)
    if factor_key == "valuation_gap":
        return getattr(decision, "valuation_gap", None)
    if factor_key == "target_weight":
        return getattr(decision, "target_weight", None)
    if factor_key == "price_to_sales":
        return getattr(decision, "current_price_to_sales", None)
    if factor_key == "price_to_gross_profit":
        return getattr(decision, "current_price_to_gross_profit", None)
    if factor_key == "current_multiple":
        cur_pgp = getattr(decision, "current_price_to_gross_profit", None)
        return cur_pgp if cur_pgp is not None else getattr(decision, "current_price_to_sales", None)
    if factor_key == "target_multiple":
        tgt_pgp = getattr(decision, "target_price_to_gross_profit", None)
        return tgt_pgp if tgt_pgp is not None else getattr(decision, "target_price_to_sales", None)
    if factor_key == "capital_adjusted_labor_efficiency":
        return getattr(decision, "capital_adjusted_labor_efficiency", None)
    if factor_key == "confidence":
        return getattr(decision, "confidence", None)
    if factor_key == "peg":
        return getattr(decision, "peg", None)
    if factor_key == "peg_rank":
        return getattr(decision, "peg_rank", None)
    return None


def _build_peg_by_convention(
    decision: Any,
    panel: dict[str, WidePanelCellDto],
    *,
    norm_convention: str,
) -> dict[str, PegConventionCellDto]:
    out: dict[str, PegConventionCellDto] = {}
    if norm_convention == "historical_cagr":
        hist_peg = str(decision.peg) if getattr(decision, "peg", None) is not None else None
        hist_rank = getattr(decision, "peg_rank", None)
        hist_reasons = [str(c) for c in (getattr(decision, "peg_reason_codes", None) or ())]
        out["historical_cagr"] = PegConventionCellDto(
            convention="historical_cagr",
            label=PEG_CONVENTION_DISPLAY_LABELS["historical_cagr"],
            peg=hist_peg,
            peg_rank=hist_rank,
            reason_codes=hist_reasons,
        )
    else:
        out["historical_cagr"] = PegConventionCellDto(
            convention="historical_cagr",
            label=PEG_CONVENTION_DISPLAY_LABELS["historical_cagr"],
            peg=None,
            peg_rank=None,
            reason_codes=[],
        )

    for conv, val_key, rank_key, fallback_reason in (
        ("consensus", "peg_consensus", "peg_consensus_rank", "growth_convention_unsourced:analyst_consensus"),
        ("geometric_cagr", "peg_geometric_cagr", "peg_geometric_cagr_rank", "insufficient_earnings_history"),
        ("guidance", "peg_guidance", "peg_guidance_rank", "growth_convention_unsourced:company_guidance"),
    ):
        cell = panel.get(val_key)
        rank_cell = panel.get(rank_key)
        peg_val = cell.value if cell and cell.value is not None else None
        rank_dec = _to_decimal(rank_cell.value) if rank_cell else None
        rank_int = int(rank_dec) if rank_dec is not None else None
        if norm_convention == conv and peg_val is None and getattr(decision, "peg", None) is not None:
            peg_val = str(decision.peg)
            rank_int = getattr(decision, "peg_rank", None)
        reasons: list[str] = []
        if peg_val is None:
            if norm_convention == conv and getattr(decision, "peg_reason_codes", None):
                reasons = [str(c) for c in decision.peg_reason_codes]
            else:
                reasons = [fallback_reason]
        out[conv] = PegConventionCellDto(
            convention=conv,
            label=PEG_CONVENTION_DISPLAY_LABELS[conv],
            peg=peg_val,
            peg_rank=rank_int,
            reason_codes=reasons,
        )
    return out


def _decision_to_dto(
    decision: Any,
    *,
    source: str,
    corpus_sha256: str,
    display_map: dict[str, EntityDisplayItem],
    provenance_map: dict[str, dict[str, Any]],
    wide_panel: dict[str, dict[str, WidePanelCellDto]],
    active_factor_key: str = "strategy_rank",
    norm_convention: str = "historical_cagr",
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
    active_cell: WidePanelCellDto | None = panel.get(active_factor_key)
    if active_cell is None:
        raw_val = _decision_factor_raw_value(decision, active_factor_key)
        if raw_val is not None:
            active_cell = WidePanelCellDto(
                node_key=active_factor_key,
                period=prov.operating_period_end or decision.cutoff_at.date().isoformat(),
                value=str(raw_val),
                confidence=str(decision.confidence) if decision.confidence is not None else None,
                availability=avail,
            )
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
        active_factor=active_cell,
        peg_by_convention=_build_peg_by_convention(decision, panel, norm_convention=norm_convention),
        provenance=prov,
    )


def _matches_search_query(decision: Any, label: str, query_lower: str) -> bool:
    if not query_lower:
        return True
    hay = " ".join(
        part
        for part in (
            label,
            decision.issuer_id,
            decision.tier,
            decision.outcome.value if hasattr(decision.outcome, "value") else decision.outcome,
        )
        if part
    ).lower()
    return query_lower in hay


def _sort_decisions(
    decisions: list[Any],
    *,
    factor_key: str,
    sort_dir: str,
    sort_panel: dict[str, dict[str, WidePanelCellDto]],
) -> list[Any]:
    is_desc = sort_dir == "desc"
    if factor_key in {"rank", "strategy_rank"}:
        if is_desc:
            return sorted(
                decisions,
                key=lambda d: (0, -d.rank, d.issuer_id) if d.rank is not None else (1, 0, d.issuer_id),
            )
        return sorted(
            decisions,
            key=lambda d: (0, d.rank, d.issuer_id) if d.rank is not None else (1, 0, d.issuer_id),
        )

    def _val_of(d: Any) -> Decimal | None:
        if factor_key in _DECISION_FACTOR_KEYS:
            return _to_decimal(_decision_factor_raw_value(d, factor_key))
        cell = sort_panel.get(d.issuer_id, {}).get(factor_key)
        return _to_decimal(cell.value) if cell else None

    if is_desc:
        return sorted(
            decisions,
            key=lambda d: (0, -v, d.issuer_id) if (v := _val_of(d)) is not None else (1, Decimal(0), d.issuer_id),
        )
    return sorted(
        decisions,
        key=lambda d: (0, v, d.issuer_id) if (v := _val_of(d)) is not None else (1, Decimal(0), d.issuer_id),
    )


def get_rankings(
    context: AccessContext,
    *,
    strategy_id: str = DASHBOARD_STRATEGY_ID,
    universe: str | None = "all",
    cutoff: str | None = None,
    convention: str | None = None,
    factor_key: str | None = None,
    sort_dir: str | None = None,
    q: str | None = None,
    offset: int = 0,
    limit: int = 1000,
    database_url: str | None = None,
) -> RankingsResponse:
    norm_universe = "all" if universe is None else (normalize_ranking_universe(universe) or "all")
    norm_convention = normalize_peg_convention(convention)
    clean_factor_key = (factor_key or "").strip() or "strategy_rank"
    factor_entry = resolve_factor_catalog_entry(clean_factor_key)
    norm_sort_dir = (
        sort_dir.strip().lower()
        if sort_dir and sort_dir.strip().lower() in {"asc", "desc"}
        else factor_entry.default_sort
    )
    clean_q = (q or "").strip()
    q_lower = clean_q.lower()
    safe_offset = max(0, offset)
    safe_limit = max(1, min(limit, 1000))
    repo = PostgresStrategyRunRepository(database_url=database_url or settings.database_url)

    def _q(
        cur: Any,
    ) -> tuple[
        StrategyRunReport | StrategyRunUnavailable,
        dict[str, EntityDisplayItem],
        dict[str, dict[str, Any]],
        dict[str, dict[str, WidePanelCellDto]],
        list[Any],
        int,
        str | None,
        list[FactorCategoryGroupDto],
    ]:
        rep = repo.get_latest_from_cursor(
            cur,
            strategy_id=strategy_id,
            context=context,
            universe=norm_universe,
            convention=norm_convention,
        )
        if isinstance(rep, StrategyRunUnavailable):
            return rep, {}, {}, {}, [], 0, None, []
        d_map = load_entity_display_items_from_cursor(cur)
        run_id = rep.strategy_run_id
        u_map = read_strategy_universe_map(cur, run_id) if (run_id and norm_universe != "all") else {}
        fallback_prov: dict[str, dict[str, Any]] = {}
        if norm_universe != "all" and not u_map and run_id:
            fallback_prov = read_strategy_provenance(cur, run_id)

        def _uid_of(iid: str) -> str | None:
            return u_map.get(iid) or fallback_prov.get(iid, {}).get("universe_id")

        target_cut = cutoff or max((d.cutoff_at.isoformat() for d in rep.decisions), default=None)
        filtered = [
            d
            for d in rep.decisions
            if (target_cut is None or d.cutoff_at.isoformat() == target_cut)
            and matches_ranking_universe(_uid_of(d.issuer_id), norm_universe)
            and _matches_search_query(d, _display_label(d.issuer_id, d_map), q_lower)
        ]

        sort_panel: dict[str, dict[str, WidePanelCellDto]] = {}
        if clean_factor_key not in _DECISION_FACTOR_KEYS:
            sort_panel = load_wide_panel_from_cursor(
                cur,
                (clean_factor_key,),
                universe=norm_universe,
                strategy_run_id=run_id,
            )

        ordered = _sort_decisions(
            filtered,
            factor_key=clean_factor_key,
            sort_dir=norm_sort_dir,
            sort_panel=sort_panel,
        )
        total_count = len(ordered)
        page_decisions = ordered[safe_offset : safe_offset + safe_limit]
        page_ids = [d.issuer_id for d in page_decisions]

        if fallback_prov:
            p_map = {iid: fallback_prov[iid] for iid in page_ids if iid in fallback_prov}
        else:
            p_map = read_strategy_provenance(cur, run_id, issuer_ids=page_ids) if (run_id and page_ids) else {}

        needed_keys = tuple(
            dict.fromkeys(
                [
                    *GPPE_VARIANT_KEYS,
                    *RANKING_PANEL_INPUT_KEYS,
                    *PEG_PANEL_KEYS,
                    *((clean_factor_key,) if clean_factor_key not in _DECISION_FACTOR_KEYS else ()),
                ]
            )
        )
        w_panel = (
            load_wide_panel_from_cursor(
                cur,
                needed_keys,
                universe=norm_universe,
                strategy_run_id=run_id,
                issuer_ids=page_ids,
            )
            if page_ids
            else {}
        )
        materialized = load_available_metric_nodes_from_cursor(cur, strategy_run_id=run_id)
        catalog = build_factor_catalog_groups(materialized, include_non_rankable=False)
        return rep, d_map, p_map, w_panel, page_decisions, total_count, target_cut, catalog

    report, display_map, prov_map, wide_panel, page_decisions, total_count, target_cutoff, catalog = with_mart_readonly(
        _q, database_url=database_url
    )

    if isinstance(report, StrategyRunUnavailable):
        return RankingsResponse(
            available=False,
            reason=report.reason,
            strategy_id=strategy_id,
            universe=norm_universe,
            convention=norm_convention,
            factor_key=clean_factor_key,
            factor_label=factor_entry.label,
            factor_value_kind=factor_entry.value_kind.value,
            sort_dir=norm_sort_dir,
            query=clean_q,
            offset=safe_offset,
            limit=safe_limit,
        )
    items = [
        _decision_to_dto(
            d,
            source=report.source,
            corpus_sha256=report.corpus_sha256,
            display_map=display_map,
            provenance_map=prov_map,
            wide_panel=wide_panel,
            active_factor_key=clean_factor_key,
            norm_convention=norm_convention,
        )
        for d in page_decisions
    ]
    page_id_set = {d.issuer_id for d in page_decisions}
    scoped_display = public_display_map({k: v for k, v in display_map.items() if k in page_id_set})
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
        factor_key=clean_factor_key,
        factor_label=factor_entry.label,
        factor_value_kind=factor_entry.value_kind.value,
        sort_dir=norm_sort_dir,
        query=clean_q,
        offset=safe_offset,
        limit=safe_limit,
        total=total_count,
        rows=items,
        display_map=scoped_display,
        factor_catalog=catalog,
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
    "get_backtest_detail",
    "get_rankings",
    "list_backtest_runs",
    "matches_ranking_universe",
    "normalize_peg_convention",
    "normalize_ranking_universe",
    "resolve_decision_availability",
    "trigger_backtest_run",
]
