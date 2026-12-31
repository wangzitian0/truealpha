"""Entities domain services: Entity 360, holdings (Module 5), themes (Module 6), supply-chain (Module 3), analyst-ratings (Module 4), and trace."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field
from truealpha_contracts.metrics import (
    FOREST_TREE_TEMPLATES,
    leaf_source_fields_for_factor,
    resolve_factor_catalog_entry,
)
from truealpha_runtime.access import AccessContext
from truealpha_runtime.issuer_modules_mart import (
    _ANALYST_RATINGS_BY_IDS_SQL,
    _SUPPLY_CHAIN_BY_IDS_SQL,
    AnalystRatings,
    IssuerModuleUnavailable,
    SupplyChainExposure,
    _display_keys_for_row,
    resolve_issuer_identity_from_cursor,
)
from truealpha_runtime.strategy_run_postgres import read_trace_lineage

from llm_service.services._db import with_mart_readonly
from llm_service.services._mart import (
    DASHBOARD_STRATEGY_ID,
    EXCLUSION_LABELS,
    PEG_CONVENTION_DISPLAY_LABELS,
    EntityDisplayItem,
    FactorCatalogItemDto,
    FactorCategoryGroupDto,
    HeadFreshnessMixin,
    PegConventionCellDto,
    StrategyDecisionItemDto,
    build_factor_catalog_groups,
    entry_to_catalog_dto,
    external_issuer_id_for_row,
    load_entity_display_items_from_cursor,
    normalize_peg_convention,
    public_display_map,
    resolve_decision_availability,
    resolve_governed_head_meta,
    served_run_predicate,
)
from llm_service.services._mart import (
    display_label as _display_label,
)
from llm_service.services._mart import (
    id_prefix_like_for_role as _id_prefix_like,
)
from llm_service.services._mart import (
    resolve_governed_head_run_id as resolve_governed_head_run_id,
)

_EXCLUSION_LABELS = EXCLUSION_LABELS

THEME_LATEST_RUN_SQL = """
  select p.run_id, max(p.cutoff) as cutoff
  from mart.issuer_theme_purity p
  where p.partition_id is not null
    and p.run_id in (
      select h.run_id
      from mart.served_head h
      join mart.served_artifact sa on sa.artifact_key = h.artifact_key
      where h.run_id is not null
        and sa.served_to = 'consumers'
    )
  group by run_id
  order by max(cutoff) desc
  limit 1
"""

THEME_ROWS_SQL = """
  select theme_id, theme, definition_version, definition_sha256,
         to_char(cutoff, 'YYYY-MM-DD"T"HH24:MI:SSOF') as cutoff,
         issuer_id, theme_share::text as theme_share,
         consolidated_revenue::text as consolidated_revenue,
         in_theme_revenue::text as in_theme_revenue,
         out_of_theme_revenue::text as out_of_theme_revenue,
         unclassified_revenue::text as unclassified_revenue,
         partition_residual::text as partition_residual,
         segments, confidence::text as confidence, reason_codes, extractor,
         availability_status, source_evidence_status,
         to_char(period_end, 'YYYY-MM-DD') as period_end
  from mart.issuer_theme_purity
  where run_id = %s and partition_id is not null
  order by theme_id, theme_share desc nulls last, issuer_id
"""

_COMPANY_DECISION_SQL = f"""
  with top_decision as (
    select d.issuer_id, d.strategy_run_id, sr.corpus_sha256,
           to_char(d.cutoff_at at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as cutoff_at,
           d.eligible, d.tier,
           d.capital_adjusted_labor_efficiency::text as capital_adjusted_labor_efficiency,
           d.labor_efficiency_metric,
           d.valuation_gap::text as valuation_gap,
           d.current_price_to_sales::text as current_price_to_sales,
           d.target_price_to_sales::text as target_price_to_sales,
           d.current_price_to_gross_profit::text as current_price_to_gross_profit,
           d.target_price_to_gross_profit::text as target_price_to_gross_profit,
           d.outcome, d.exclusion_reason, d.rank,
           d.target_weight::text as target_weight,
           d.peg::text as peg, d.peg_rank, d.peg_reason_codes,
           d.availability_status,
           d.source_evidence_status,
           scope.capture_run_id
    from mart.strategy_decisions d
    left join mart.strategy_runs sr on sr.strategy_run_id = d.strategy_run_id
    left join mart.strategy_run_capture scope on scope.strategy_run_id = d.strategy_run_id
    where d.issuer_id = any(%s::text[])
      and {served_run_predicate("scope.capture_run_id")}
    order by d.cutoff_at desc
    limit 1
  )
  select td.issuer_id, td.strategy_run_id, td.corpus_sha256,
         td.cutoff_at,
         td.eligible, td.tier,
         td.capital_adjusted_labor_efficiency,
         td.labor_efficiency_metric,
         td.valuation_gap,
         td.current_price_to_sales,
         td.target_price_to_sales,
         td.current_price_to_gross_profit,
         td.target_price_to_gross_profit,
         td.outcome, td.exclusion_reason, td.rank,
         td.target_weight,
         td.peg, td.peg_rank, td.peg_reason_codes,
         td.availability_status,
         td.source_evidence_status,
         m.confidence, m.reason_codes,
         sh.head_age_hours, sh.head_limit_hours, sh.head_freshness,
         (sh.head_run_id is not null) as head_governed
  from top_decision td
  left join lateral (
    select m.confidence::text as confidence, m.reason_codes
    from mart.metric_node_values m
    where m.run_id = td.capture_run_id
      and m.issuer_id = td.issuer_id
      and m.node_key = coalesce(td.labor_efficiency_metric, 'gppe_uniform_charge_v0')
    order by m.period desc, m.node_id
    limit 1
  ) m on true
  left join lateral (
    select h.run_id as head_run_id,
           h.age_hours::double precision as head_age_hours,
           h.limit_hours::double precision as head_limit_hours,
           h.freshness as head_freshness
    from mart.served_head h
    join mart.served_artifact sa on sa.artifact_key = h.artifact_key
    where h.run_id = td.capture_run_id
      and h.run_id is not null
      and sa.served_to = 'consumers'
    order by h.advanced_at desc
    limit 1
  ) sh on true
"""
_FUND_VIRTUAL_COLS = (
    "f.fund_id, coalesce(f.fund_name, f.fund_id) as fund_name,"
    ' to_char(f.cutoff, \'YYYY-MM-DD"T"HH24:MI:SS"Z"\') as cutoff,'
    " to_char(f.report_period, 'YYYY-MM-DD') as report_period,"
    " f.weighted_valuation_gap::text as weighted_valuation_gap, f.valuation_basis,"
    " f.total_weight_pct::text as total_weight_pct, f.resolved_weight_pct::text as resolved_weight_pct,"
    " f.valued_weight_pct::text as valued_weight_pct, f.lines, f.valued_lines,"
    " f.virtual_revenue::text as virtual_revenue,"
    " f.virtual_gross_profit::text as virtual_gross_profit,"
    " f.virtual_employees::text as virtual_employees,"
    " f.virtual_gppe::text as virtual_gppe,"
    " f.confidence::text as confidence, coalesce(f.availability_status, 'unavailable') as availability_status,"
    " f.source_evidence_status, f.reason_codes"
)


class TraceNodeValueDto(BaseModel):
    node_key: str
    period: str | None = None
    value: str | None = None
    unit: str | None = None
    confidence: str | None = None
    availability_status: str = "unavailable"
    reason_codes: list[str] = Field(default_factory=list)


class FactorForestNodeDto(BaseModel):
    node_key: str
    label: str
    short_label: str
    category_id: str
    tags: list[str] = Field(default_factory=list)
    node_kind: str
    value_kind: str
    value: str | None = None
    unit: str | None = None
    period: str | None = None
    confidence: str | None = None
    availability_status: str = "unavailable"
    reason_codes: list[str] = Field(default_factory=list)
    formula_op: str | None = None
    formula_display: str | None = None
    rankable: bool = True
    history_periods_count: int = 0
    children: list[FactorForestNodeDto] = Field(default_factory=list)


FactorForestNodeDto.model_rebuild()


class FactorTreeDto(BaseModel):
    tree_key: str
    title: str
    subtitle: str
    category_id: str
    applicable: bool = True
    applicability_note: str | None = None
    node_count: int = 0
    available_count: int = 0
    roots: list[FactorForestNodeDto] = Field(default_factory=list)


class ObservationVintageDto(BaseModel):
    observation_id: str
    field_key: str
    semantic_type: str
    value: str | None = None
    currency: str | None = None
    valid_period: str | None = None
    form: str | None = None
    fiscal_year: str | None = None
    fiscal_period: str | None = None
    filing_date: str | None = None
    accession: str | None = None
    knowable_at: str
    recorded_at: str
    parser_version: str
    mapping_version: str
    is_restatement: bool = False
    supersedes_observation_id: str | None = None
    confidence: str | None = None
    freshness_state: str = "unknown"
    is_active_in_served_head: bool = False
    source_vintage_id: str
    raw_fetch_id: int | None = None
    raw_object_id: str | None = None
    raw_source: str | None = None
    raw_source_record_id: str | None = None
    raw_payload_sha256: str | None = None
    raw_content_type: str | None = None
    raw_byte_length: int | None = None
    raw_fetched_at: str | None = None
    evidence_quote: str | None = None
    external_filing_url: str | None = None


class TraceResponse(BaseModel):
    available: bool = True
    reason: str | None = None
    trace_id: str = ""
    strategy_id: str = DASHBOARD_STRATEGY_ID
    issuer_id: str = ""
    label: str = ""
    cutoff_at: str = ""
    corpus_sha256: str = ""
    lineage_result_id: str | None = None
    lineage_inputs: list[dict[str, Any]] = Field(default_factory=list)
    decision: StrategyDecisionItemDto | None = None
    node_values: list[TraceNodeValueDto] = Field(default_factory=list)
    selected_node_key: str | None = None
    selected_node_meta: FactorCatalogItemDto | None = None
    consumed_leaf_keys: list[str] = Field(default_factory=list)
    available_nodes: list[FactorCatalogItemDto] = Field(default_factory=list)
    node_period_history: list[TraceNodeValueDto] = Field(default_factory=list)
    observation_vintages: list[ObservationVintageDto] = Field(default_factory=list)


class ThemePurityRowDto(BaseModel):
    issuer_id: str
    label: str
    theme_share: str | None = None
    consolidated_revenue: str
    in_theme_revenue: str
    out_of_theme_revenue: str
    unclassified_revenue: str
    partition_residual: str
    segments: int | None = None
    confidence: str | None = None
    reason_codes: list[str] = Field(default_factory=list)
    extractor: str
    availability_status: str
    source_evidence_status: str
    period_end: str


class ThemePurityGroupDto(BaseModel):
    theme_id: str
    theme: str
    definition_version: str
    definition_sha256: str
    cutoff: str
    run_id: str
    rows: list[ThemePurityRowDto] = Field(default_factory=list)


class ThemesResponse(HeadFreshnessMixin):
    groups: list[ThemePurityGroupDto] = Field(default_factory=list)
    unvisited_count: int = 0


class ValuedHoldingRowDto(BaseModel):
    holding_name: str
    ticker: str | None = None
    weight_pct: str | None = None
    current_ps: str | None = None
    target_ps_midpoint: str | None = None
    current_pgp: str | None = None
    target_pgp_midpoint: str | None = None
    valuation_gap: str | None = None
    tier: str | None = None
    availability: str | None = None


class FundValuationDto(BaseModel):
    fund_id: str
    fund_name: str
    report_period: str
    run_id: str | None = None
    valued_weight_pct: str = "0.00"
    resolved_weight_pct: str = "0.00"
    total_weight_pct: str = "0.00"
    weighted_gap: str | None = None
    weighted_gap_basis: str | None = None
    virtual_revenue: str | None = None
    virtual_gross_profit: str | None = None
    virtual_employees: str | None = None
    virtual_gppe: str | None = None
    confidence: str | None = None
    availability_status: str | None = None
    source_evidence_status: str | None = None
    reason_codes: list[str] = Field(default_factory=list)
    lines: list[ValuedHoldingRowDto] = Field(default_factory=list)


class FundValuationsResponse(HeadFreshnessMixin):
    funds: list[FundValuationDto] = Field(default_factory=list)


class IssuerBasicInfoDto(BaseModel):
    canonical_name: str | None = None
    primary_ticker: str | None = None
    primary_exchange: str | None = None
    cik: str | None = None
    sic: str | None = None
    sic_description: str | None = None
    sector_gics_or_sic: str | None = None
    fiscal_year_end: str | None = None
    state_of_incorporation: str | None = None
    entity_type: str | None = None
    market_cap: str | None = None
    market_cap_confidence: str | None = None
    shares_outstanding: str | None = None
    close_price: str | None = None
    as_of_cutoff: str | None = None


class EntityDetailResponse(HeadFreshnessMixin):
    issuer_id: str
    label: str
    basic_info: IssuerBasicInfoDto | None = None
    decisions: list[StrategyDecisionItemDto] = Field(default_factory=list)
    node_values: list[TraceNodeValueDto] = Field(default_factory=list)
    themes: list[dict[str, Any]] = Field(default_factory=list)
    analyst_ratings: AnalystRatings | None = None
    supply_chain_exposure: SupplyChainExposure | None = None
    display_map: dict[str, EntityDisplayItem] = Field(default_factory=dict)
    peg_conventions: dict[str, PegConventionCellDto] = Field(default_factory=dict)
    factor_forest: list[FactorTreeDto] = Field(default_factory=list)
    factor_groups: list[FactorCategoryGroupDto] = Field(default_factory=list)


_TRACE_INPUT_KEYS = (
    ("gross_profit", "financial-fact", True),
    ("pre_provision_profit", "financial-fact", True),
    ("stockholders_equity", "financial-fact", True),
    ("preferred_stock_value", "financial-fact", True),
    ("goodwill", "financial-fact", True),
    ("intangible_assets_net_excluding_goodwill", "financial-fact", True),
    ("total_assets", "financial-fact", True),
    ("headcount", "financial-fact", False),
    ("revenue", "financial-fact", True),
    ("shares_outstanding", "financial-fact", False),
    ("close", "market-price", True),
)
_OPTIONAL_BRANCH_INPUT_KEYS = frozenset(
    {
        "gross_profit",
        "pre_provision_profit",
        "stockholders_equity",
        "preferred_stock_value",
        "goodwill",
        "intangible_assets_net_excluding_goodwill",
    }
)


def _extract_lineage_inputs(lineage: Any, listing_id: str | None) -> list[dict[str, Any]]:
    if not isinstance(lineage, list):
        return []
    carriers = [
        item
        for item in lineage
        if isinstance(item, dict)
        and item.get("semantic_type") in {"financial-fact", "market-price"}
        and (listing_id is None or (item.get("inputs") or {}).get("listing_id") == listing_id)
    ]
    out: list[dict[str, Any]] = []
    for key, stype, monetary in _TRACE_INPUT_KEYS:
        item = next((c for c in carriers if c.get("semantic_type") == stype), None)
        inputs = (item or {}).get("inputs") or {}
        filing = (((item or {}).get("vintage")) or {}).get(key) or {}
        raw_val = inputs.get(key)
        if raw_val is None and key in _OPTIONAL_BRANCH_INPUT_KEYS:
            continue
        curr = inputs.get("currency") if monetary and raw_val is not None else None
        know = (
            filing.get("filed")
            or (filing.get("knowable_at") if key == "headcount" else None)
            or (item or {}).get("knowable_at")
        )
        period_val = filing.get("period_end")
        if period_val is None and key == "close":
            valid_from = (item or {}).get("valid_from")
            period_val = str(valid_from)[:10] if valid_from else (str(know)[:10] if know else None)
        src = (
            (filing.get("raw") or filing.get("evidence_ref"))
            if key == "headcount"
            else (item or {}).get("source_vintage_id")
        )
        out.append(
            {
                "key": key,
                "value": f"{raw_val} {curr}"
                if raw_val is not None and curr
                else (str(raw_val) if raw_val is not None else None),
                "period": period_val,
                "knowable_at": know,
                "accession": filing.get("accession"),
                "source": src,
            }
        )
    return out


def _entity_display_item_from_parts(issuer_id: str, ticker: str, display_name: str | None) -> EntityDisplayItem:
    clean_name = (display_name or "").strip() or None
    if ticker and clean_name:
        label = clean_name if clean_name.startswith(f"{ticker} ·") else f"{ticker} · {clean_name}"
    else:
        label = ticker or clean_name or issuer_id
    return EntityDisplayItem(issuer_id=issuer_id, ticker=ticker, display_name=clean_name, label=label)


_SINGLE_ENTITY_DISPLAY_SQL = """
select ei.entity_id::text as issuer_id,
       coalesce(
         case
           when split_part(ei.listing_id, ':', 2) in ('xnas', 'xnys', 'arcx', 'bats')
             then nullif(upper(split_part(ei.listing_id, ':', 3)), '')
         end,
         nullif(btrim(ei.current_ticker), '')
       ) as ticker,
       nullif(btrim(ei.name), '') as display_name,
       ei.legacy_id,
       nullif(btrim(ei.cik), '') as cik,
       nullif(btrim(ei.lei), '') as lei
from mart.entity_identity ei
where ei.kind = 'issuer'
  and (ei.entity_id::text = any(%s::text[]) or ei.legacy_id = any(%s::text[]))
order by (nullif(btrim(ei.name), '') is not null
          and (ei.listing_id is not null or nullif(btrim(ei.current_ticker), '') is not null)) desc,
         (ei.listing_id is not null) desc,
         (nullif(btrim(ei.current_ticker), '') is not null) desc,
         (nullif(btrim(ei.name), '') is not null) desc,
         ei.entity_id::text
"""


def _display_item_rank(item: EntityDisplayItem) -> tuple[bool, bool, bool]:
    return (bool(item.ticker and item.display_name), bool(item.ticker), bool(item.display_name))


def _set_preferred_display_item(
    out: dict[str, EntityDisplayItem],
    key: str,
    item: EntityDisplayItem,
    *,
    force_equal: bool = False,
) -> None:
    existing = out.get(key)
    if existing is None or _display_item_rank(item) > _display_item_rank(existing):
        out[key] = item
    elif force_equal and _display_item_rank(item) == _display_item_rank(existing):
        out[key] = item


def _fetch_issuer_display_map_from_cursor(
    cur: Any,
    issuer_id: str,
    candidates: list[str],
    legacy_by_entity: dict[str, str],
) -> dict[str, EntityDisplayItem]:
    cur.execute(_SINGLE_ENTITY_DISPLAY_SQL, (candidates, candidates))
    out: dict[str, EntityDisplayItem] = {}
    for row in cur.fetchall():
        iid = str(row["issuer_id"])
        public_id = legacy_by_entity.get(iid) or external_issuer_id_for_row(row)
        item = _entity_display_item_from_parts(public_id, str(row.get("ticker") or "").strip(), row.get("display_name"))
        for idx, key in enumerate(_display_keys_for_row(row)):
            _set_preferred_display_item(out, key, item, force_equal=(idx == 0))
        if leg := legacy_by_entity.get(iid):
            _set_preferred_display_item(out, leg, item)
    best_item = max(out.values(), key=_display_item_rank, default=None)
    if issuer_id not in out:
        for cand in candidates:
            if matched := out.get(cand):
                out[issuer_id] = matched
                break
    if best_item is not None and (
        issuer_id not in out or _display_item_rank(best_item) > _display_item_rank(out[issuer_id])
    ):
        out[issuer_id] = best_item
    return out


def _fetch_trace_nodes_from_cursor(cur: Any, candidates: list[str]) -> list[TraceNodeValueDto]:
    # An issuer can be a member of several universes, and each universe has its own served head.
    # Keep one row for each node and period: the row of the most recently advanced head.
    node_sql = """
      select node_key, period, value, unit, confidence, availability_status, reason_codes
      from (
        select distinct on (v.node_id, v.period)
               v.node_key, v.period, v.value::text as value, v.unit, v.confidence::text as confidence,
               coalesce(v.availability_status, 'unavailable') as availability_status, v.reason_codes
        from mart.metric_node_values v
        join mart.served_head h on h.run_id = v.run_id
        join mart.served_artifact sa on sa.artifact_key = h.artifact_key
        where v.issuer_id = any(%s::text[])
          and h.run_id is not null
          and sa.served_to = 'consumers'
        order by v.node_id, v.period, h.advanced_at desc, v.run_id
      ) one_head_per_node
      order by node_key, period desc
      limit 500
    """
    cur.execute(node_sql, (candidates,))
    return [
        TraceNodeValueDto(
            node_key=str(r["node_key"]),
            period=r.get("period"),
            value=r.get("value"),
            unit=r.get("unit"),
            confidence=r.get("confidence"),
            availability_status=str(r.get("availability_status") or "unavailable"),
            reason_codes=list(r.get("reason_codes") or ()),
        )
        for r in cur.fetchall()
    ]


def _fetch_module_row_from_cursor(cur: Any, sql: str, candidates: list[str]) -> dict[str, Any] | None:
    cur.execute(sql, (candidates,))
    row = cur.fetchone()
    if row is None:
        return None
    return {**row, "reason_codes": tuple(str(c) for c in row.get("reason_codes") or ())}


def _opt_str(row: dict[str, Any] | None, key: str) -> str | None:
    if not row:
        return None
    val = row.get(key)
    return str(val) if val is not None else None


def _opt_int(row: dict[str, Any] | None, key: str) -> int | None:
    if not row:
        return None
    val = row.get(key)
    return int(val) if isinstance(val, int) and not isinstance(val, bool) else None


def _decision_row_to_dto(row: dict[str, Any], *, display_map: dict[str, EntityDisplayItem]) -> StrategyDecisionItemDto:
    iid = str(row["issuer_id"])
    cutoff_at = str(row.get("cutoff_at") or "")
    corpus_sha256 = str(row.get("corpus_sha256") or "")
    cur_ps = _opt_str(row, "current_price_to_sales")
    tgt_ps = _opt_str(row, "target_price_to_sales")
    cur_pgp = _opt_str(row, "current_price_to_gross_profit")
    tgt_pgp = _opt_str(row, "target_price_to_gross_profit")
    basis = (
        "price_to_gross_profit"
        if cur_pgp is not None or tgt_pgp is not None
        else ("price_to_sales" if cur_ps is not None or tgt_ps is not None else None)
    )
    cur_mult = cur_pgp if basis == "price_to_gross_profit" else cur_ps
    tgt_mult = tgt_pgp if basis == "price_to_gross_profit" else tgt_ps
    cap_eff = _opt_str(row, "capital_adjusted_labor_efficiency")
    outcome = str(row.get("outcome") or "unavailable")
    excl = _opt_str(row, "exclusion_reason")
    avail_status = _opt_str(row, "availability_status")
    tier = _opt_str(row, "tier")
    avail = resolve_decision_availability(
        avail_status,
        outcome,
        has_metrics=(tier is not None or cur_ps is not None or cur_pgp is not None or cap_eff is not None),
    )
    trace_payload = f"mart:{corpus_sha256[:12]}:{iid}:{cutoff_at}"
    trace_id = f"trace:{hashlib.sha256(trace_payload.encode()).hexdigest()[:16]}"
    return StrategyDecisionItemDto(
        issuer_id=iid,
        label=_display_label(iid, display_map),
        cutoff_at=cutoff_at,
        outcome=outcome,
        eligible=bool(row.get("eligible")),
        tier=tier,
        capital_adjusted_labor_efficiency=cap_eff,
        labor_efficiency_metric=_opt_str(row, "labor_efficiency_metric"),
        current_price_to_sales=cur_ps,
        target_price_to_sales=tgt_ps,
        current_price_to_gross_profit=cur_pgp,
        target_price_to_gross_profit=tgt_pgp,
        valuation_basis=basis,
        current_multiple=cur_mult,
        target_multiple=tgt_mult,
        valuation_gap=_opt_str(row, "valuation_gap"),
        confidence=_opt_str(row, "confidence"),
        exclusion_reason=excl,
        exclusion_label=_EXCLUSION_LABELS.get(excl) if excl else None,
        rank=_opt_int(row, "rank"),
        target_weight=_opt_str(row, "target_weight"),
        peg=_opt_str(row, "peg"),
        peg_rank=_opt_int(row, "peg_rank"),
        availability=avail,
        source_evidence_status=_opt_str(row, "source_evidence_status"),
        peg_reason_codes=[str(c) for c in (row.get("peg_reason_codes") or ())],
        trace_id=trace_id,
    )


def _parses_as_instant(value: str) -> bool:
    """True when `value` is an ISO 8601 date or timestamp. The lineage query casts it with `::timestamptz`."""
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


_ACCESSION_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
_OBSERVATION_VINTAGES_SQL = """
with matched_ids as materialized (
  select observation_id, semantic_type, knowable_at, recorded_at
  from (
    select observation_id, semantic_type, knowable_at, recorded_at
    from mart.issuer_observation_vintages
    where subject_id = any(%s::text[])
    union
    select observation_id, semantic_type, knowable_at, recorded_at
    from mart.issuer_observation_vintages
    where payload_issuer_id = any(%s::text[])
  ) dedup
),
ranked_ids as materialized (
  select observation_id
  from (
    select observation_id,
           row_number() over (
             partition by semantic_type
             order by knowable_at desc, recorded_at desc, observation_id desc
           ) as rn
    from matched_ids
  ) r
  where r.rn <= 30
)
select v.observation_id, v.subject_kind, v.subject_id, v.payload_issuer_id, v.payload_listing_id,
       v.semantic_type, v.semantic_version, v.valid_from, v.valid_to, v.knowable_at, v.recorded_at,
       v.parser_version, v.mapping_version, v.is_restatement, v.supersedes_observation_id,
       v.confidence::text as confidence, v.freshness_state, v.normalized_payload_sha256,
       v.source_vintage_id, v.source_request_id, v.vintage_record_id, v.source_published_at,
       v.raw_object_id, v.raw_fetch_id, v.raw_source, v.raw_source_record_id,
       v.raw_payload_sha256, v.raw_content_type, v.raw_byte_length, v.raw_fetched_at,
       v.vintage_json, v.scalar_fields
from ranked_ids r
join mart.issuer_observation_vintages v using (observation_id)
order by v.knowable_at desc, v.recorded_at desc, v.observation_id desc
"""
_DEFAULT_TRACE_FIELD_KEYS: tuple[str, ...] = tuple(k for k, _, _ in _TRACE_INPUT_KEYS)


def _iso_or_str(val: Any) -> str:
    if val is None:
        return ""
    if hasattr(val, "isoformat"):
        return str(val.isoformat())
    return str(val)


def _sec_edgar_url(cik: str | None, accession: str | None) -> str | None:
    if not cik or not accession:
        return None
    clean_acc = accession.strip()
    if not _ACCESSION_RE.match(clean_acc):
        return None
    clean_cik = "".join(ch for ch in cik if ch.isdigit()).lstrip("0")
    if not clean_cik:
        return None
    return f"https://www.sec.gov/Archives/edgar/data/{clean_cik}/{clean_acc.replace('-', '')}/{clean_acc}-index.htm"


def _extract_observation_vintages(
    obs_rows: list[dict[str, Any]],
    *,
    lineage: Any,
    target_fields: tuple[str, ...],
    cik: str | None,
) -> list[ObservationVintageDto]:
    active_obs_ids: set[str] = set()
    active_vintage_ids: set[str] = set()
    if isinstance(lineage, list):
        for item in lineage:
            if not isinstance(item, dict):
                continue
            if isinstance(oid := item.get("observation_id"), str) and oid:
                active_obs_ids.add(oid)
            if isinstance(vid := item.get("source_vintage_id"), str) and vid:
                active_vintage_ids.add(vid)

    target_set = set(target_fields)
    out: list[ObservationVintageDto] = []
    for row in obs_rows:
        raw_scalars = row.get("scalar_fields")
        scalars: dict[str, Any] = raw_scalars if isinstance(raw_scalars, dict) else {}
        raw_vintage = row.get("vintage_json")
        vintage_map: dict[str, Any] = raw_vintage if isinstance(raw_vintage, dict) else {}
        obs_id = str(row.get("observation_id") or "")
        src_vid = str(row.get("source_vintage_id") or "")
        is_active = (obs_id in active_obs_ids) or (src_vid in active_vintage_ids)
        curr = scalars.get("currency")
        curr_str = str(curr) if isinstance(curr, str) and curr else None
        raw_fetch_id = row.get("raw_fetch_id")
        fetch_id_int = int(raw_fetch_id) if isinstance(raw_fetch_id, int) and not isinstance(raw_fetch_id, bool) else None
        byte_len = row.get("raw_byte_length")
        byte_len_int = int(byte_len) if isinstance(byte_len, int) and not isinstance(byte_len, bool) else None
        valid_from_str = _iso_or_str(row.get("valid_from"))[:10] or None

        matched_keys = [k for k in target_fields if k in scalars and scalars[k] is not None]
        if not matched_keys and target_set:
            continue
        for fkey in matched_keys:
            raw_f_meta = vintage_map.get(fkey)
            f_meta: dict[str, Any] = raw_f_meta if isinstance(raw_f_meta, dict) else {}
            acc = str(f_meta["accession"]) if f_meta.get("accession") else None
            quote = f_meta.get("evidence_ref") or f_meta.get("raw")
            quote_str = str(quote) if quote is not None and str(quote).strip() else None
            period_val = (
                str(f_meta["period_end"])
                if f_meta.get("period_end")
                else valid_from_str
            )
            out.append(
                ObservationVintageDto(
                    observation_id=obs_id,
                    field_key=fkey,
                    semantic_type=str(row.get("semantic_type") or ""),
                    value=str(scalars[fkey]),
                    currency=curr_str if fkey not in {"headcount", "employees_total", "shares_outstanding"} else None,
                    valid_period=period_val,
                    form=str(f_meta["form"]) if f_meta.get("form") else None,
                    fiscal_year=str(f_meta["fy"]) if f_meta.get("fy") is not None else None,
                    fiscal_period=str(f_meta["fp"]) if f_meta.get("fp") else None,
                    filing_date=str(f_meta["filed"]) if f_meta.get("filed") else None,
                    accession=acc,
                    knowable_at=_iso_or_str(row.get("knowable_at")),
                    recorded_at=_iso_or_str(row.get("recorded_at")),
                    parser_version=str(row.get("parser_version") or ""),
                    mapping_version=str(row.get("mapping_version") or ""),
                    is_restatement=bool(row.get("is_restatement")),
                    supersedes_observation_id=(
                        str(row["supersedes_observation_id"]) if row.get("supersedes_observation_id") else None
                    ),
                    confidence=str(row["confidence"]) if row.get("confidence") is not None else None,
                    freshness_state=str(row.get("freshness_state") or "unknown"),
                    is_active_in_served_head=is_active,
                    source_vintage_id=src_vid,
                    raw_fetch_id=fetch_id_int,
                    raw_object_id=str(row["raw_object_id"]) if row.get("raw_object_id") else None,
                    raw_source=str(row["raw_source"]) if row.get("raw_source") else None,
                    raw_source_record_id=str(row["raw_source_record_id"]) if row.get("raw_source_record_id") else None,
                    raw_payload_sha256=str(row["raw_payload_sha256"]) if row.get("raw_payload_sha256") else None,
                    raw_content_type=str(row["raw_content_type"]) if row.get("raw_content_type") else None,
                    raw_byte_length=byte_len_int,
                    raw_fetched_at=_iso_or_str(row.get("raw_fetched_at")) or None,
                    evidence_quote=quote_str,
                    external_filing_url=_sec_edgar_url(cik, acc),
                )
            )
    return out


def get_trace(
    context: AccessContext,
    *,
    issuer_id: str,
    cutoff: str | None = None,
    node_key: str | None = None,
    candidates: list[str] | None = None,
    database_url: str | None = None,
) -> TraceResponse:
    del context
    if cutoff is not None and not _parses_as_instant(cutoff):
        return TraceResponse(available=False, reason="invalid_cutoff", issuer_id=issuer_id)

    clean_node_key = (node_key or "").strip() or None
    target_fields = (
        leaf_source_fields_for_factor(clean_node_key)
        if clean_node_key
        else _DEFAULT_TRACE_FIELD_KEYS
    ) or _DEFAULT_TRACE_FIELD_KEYS

    def _q(
        cur: Any,
    ) -> tuple[
        StrategyDecisionItemDto | None,
        str,
        str,
        list[TraceNodeValueDto],
        str | None,
        list[dict[str, Any]],
        list[ObservationVintageDto],
    ]:
        if candidates is not None:
            cand = list(candidates)
            legacy_by_entity: dict[str, str] = {}
        else:
            cand, legacy_by_entity = resolve_issuer_identity_from_cursor(cur, issuer_id)
        row = _fetch_company_decision_from_cursor(cur, cand, legacy_by_entity)
        if row is not None:
            resolved_iid = str(row["issuer_id"])
            display_map = _fetch_issuer_display_map_from_cursor(cur, resolved_iid, cand, legacy_by_entity)
            resolved_dec: StrategyDecisionItemDto | None = _decision_row_to_dto(row, display_map=display_map)
            run_id = str(row.get("strategy_run_id") or "")
            corpus_sha = str(row.get("corpus_sha256") or "")
        else:
            resolved_dec = None
            resolved_iid = issuer_id
            run_id = ""
            corpus_sha = ""
        nodes = _fetch_trace_nodes_from_cursor(cur, cand)
        res_id: str | None = None
        lin_inputs: list[dict[str, Any]] = []
        raw_lineage: Any = None
        list_id: str | None = None
        target_cutoff = resolved_dec.cutoff_at if resolved_dec else cutoff
        if run_id and target_cutoff:
            res_id, list_id, raw_lineage = read_trace_lineage(cur, run_id, resolved_iid, target_cutoff, cand)
            lin_inputs = _extract_lineage_inputs(raw_lineage, list_id)
        obs_cands = list(dict.fromkeys([*cand, *([list_id] if list_id else [])]))
        cur.execute(_OBSERVATION_VINTAGES_SQL, (obs_cands, obs_cands))
        obs_rows = [r for r in cur.fetchall() if isinstance(r, dict)]
        cik_vals = _extract_cik_candidates(obs_cands)
        vintages = _extract_observation_vintages(
            obs_rows,
            lineage=raw_lineage,
            target_fields=target_fields,
            cik=cik_vals[0] if cik_vals else None,
        )
        return resolved_dec, resolved_iid, corpus_sha, nodes, res_id, lin_inputs, vintages

    resolved_dec, resolved_iid, corpus_sha, nodes, lineage_result_id, lineage_inputs, observation_vintages = (
        with_mart_readonly(_q, database_url=database_url)
    )
    node_unit_map: dict[str, str | None] = {}
    for n in nodes:
        node_unit_map.setdefault(n.node_key, n.unit)
    available_nodes = [
        entry_to_catalog_dto(resolve_factor_catalog_entry(k, unit=node_unit_map.get(k)), unit=node_unit_map.get(k))
        for k in sorted(dict.fromkeys([*node_unit_map.keys(), *_DEFAULT_TRACE_FIELD_KEYS]))
    ]
    selected_meta = (
        entry_to_catalog_dto(
            resolve_factor_catalog_entry(clean_node_key, unit=node_unit_map.get(clean_node_key)),
            unit=node_unit_map.get(clean_node_key),
        )
        if clean_node_key
        else None
    )
    period_history = (
        [n for n in nodes if n.node_key == clean_node_key]
        if clean_node_key
        else []
    )
    return TraceResponse(
        available=resolved_dec is not None or bool(nodes) or bool(observation_vintages),
        reason=None if (resolved_dec or nodes or observation_vintages) else "trace_not_found",
        trace_id=resolved_dec.trace_id if resolved_dec else "",
        issuer_id=resolved_iid,
        label=resolved_dec.label if resolved_dec else resolved_iid,
        cutoff_at=resolved_dec.cutoff_at if resolved_dec else (cutoff or ""),
        corpus_sha256=corpus_sha,
        lineage_result_id=lineage_result_id,
        lineage_inputs=lineage_inputs,
        decision=resolved_dec,
        node_values=nodes,
        selected_node_key=clean_node_key,
        selected_node_meta=selected_meta,
        consumed_leaf_keys=list(target_fields),
        available_nodes=available_nodes,
        node_period_history=period_history,
        observation_vintages=observation_vintages,
    )


def _extract_cik_candidates(candidates: list[str]) -> list[str]:
    out: list[str] = []
    for raw in candidates:
        parts = str(raw).strip().lower().split(":")
        if len(parts) >= 2 and parts[-2] == "cik" and parts[-1].isdigit():
            val = parts[-1].zfill(10)
            if val not in out:
                out.append(val)
    return out


_ISSUER_BASIC_INFO_SQL = """
with matched_issuers as materialized (
  select ei.entity_id
  from mart.entity_identity ei
  where ei.kind = 'issuer'
    and ei.entity_id::text = any(%s::text[])
  union
  select ei.entity_id
  from mart.entity_identity ei
  where ei.kind = 'issuer'
    and ei.cik is not null
    and lpad(btrim(ei.cik), 10, '0') = any(%s::text[])
  union
  select p.issuer_id as entity_id
  from mart.issuer_profiles p
  where p.cik = any(array(
    select c::integer from unnest(%s::text[]) as c
    where c ~ '^[0-9]{1,10}$' and c::bigint between 1 and 2147483647
  ))
),
matched_keys as materialized (
  select ei.entity_id,
         ei.entity_id::text as issuer_id,
         ei.legacy_id,
         ei.name,
         ei.current_ticker,
         ei.cik,
         ei.listing_id
  from matched_issuers mi
  join mart.entity_identity ei on ei.entity_id = mi.entity_id
  where ei.kind = 'issuer'
),
active_heads as materialized (
  select h.run_id, h.advanced_at
  from mart.served_head h
  join mart.served_artifact sa on sa.artifact_key = h.artifact_key
  where h.run_id is not null
    and sa.served_to = 'consumers'::text
),
lookup_keys as materialized (
  select issuer_id as lookup_id from matched_keys
  union
  select legacy_id as lookup_id from matched_keys where legacy_id is not null
),
latest_nodes as (
  select distinct on (m.issuer_id, m.node_key)
         m.issuer_id,
         m.node_key,
         m.value,
         m.confidence,
         m.period
  from mart.metric_node_values m
  join active_heads h on h.run_id = m.run_id
  join lookup_keys lk on lk.lookup_id = m.issuer_id
  where m.node_key in ('market_cap', 'shares_outstanding', 'price')
  order by m.issuer_id, m.node_key, h.advanced_at desc, m.period desc, m.run_id desc
),
mkt_by_issuer as (
  select issuer_id,
         max(case when node_key = 'market_cap' then value end) as market_cap,
         max(case when node_key = 'market_cap' then confidence end) as market_cap_confidence,
         max(case when node_key = 'shares_outstanding' then value end) as shares_outstanding,
         max(case when node_key = 'price' then value end) as close_price,
         max(period) as as_of_cutoff
  from latest_nodes
  group by issuer_id
)
select ei.name as canonical_name,
       coalesce(
         case
           when split_part(ei.listing_id, ':', 2) in ('xnas', 'xnys', 'arcx', 'bats')
             then nullif(upper(split_part(ei.listing_id, ':', 3)), '')
         end,
         ei.current_ticker
       ) as primary_ticker,
       coalesce(p.primary_exchange, nullif(split_part(ei.listing_id, ':', 2), '')) as primary_exchange,
       coalesce(lpad(p.cik::text, 10, '0'), ei.cik) as cik,
       p.sic,
       p.sic_description,
       coalesce(p.sic_description, p.category) as sector_gics_or_sic,
       p.fiscal_year_end,
       p.state_of_incorporation,
       p.entity_type,
       coalesce(mkt_e.market_cap, mkt_l.market_cap)::text as market_cap,
       coalesce(mkt_e.market_cap_confidence, mkt_l.market_cap_confidence)::text as market_cap_confidence,
       coalesce(mkt_e.shares_outstanding, mkt_l.shares_outstanding)::text as shares_outstanding,
       coalesce(mkt_e.close_price, mkt_l.close_price)::text as close_price,
       coalesce(mkt_e.as_of_cutoff, mkt_l.as_of_cutoff) as as_of_cutoff
from matched_keys ei
left join lateral (
  select p.cik,
         p.sic,
         p.sic_description,
         p.category,
         p.fiscal_year_end,
         p.state_of_incorporation,
         p.entity_type,
         p.primary_exchange,
         (p.issuer_id = ei.entity_id) as exact_match
  from mart.issuer_profiles p
  where p.issuer_id = ei.entity_id
     or (ei.cik ~ '^[0-9]+$' and ei.cik::bigint between 1 and 2147483647 and p.cik = ei.cik::integer)
  order by (p.issuer_id = ei.entity_id) desc, p.knowable_at desc, p.recorded_at desc
  limit 1
) p on true
left join mkt_by_issuer mkt_e on mkt_e.issuer_id = ei.issuer_id
left join mkt_by_issuer mkt_l on ei.legacy_id is not null and mkt_l.issuer_id = ei.legacy_id
order by (ei.issuer_id = any(%s::text[])) desc,
         (coalesce(mkt_e.market_cap, mkt_l.market_cap) is not null) desc,
         (p.exact_match is true) desc,
         (p.sic is not null) desc,
         (coalesce(p.primary_exchange, nullif(split_part(ei.listing_id, ':', 2), '')) ~ '^[A-Z]+$') desc,
         (ei.current_ticker is not null) desc,
         ei.issuer_id
limit 1
"""


def _fetch_issuer_basic_info_from_cursor(cur: Any, candidates: list[str]) -> IssuerBasicInfoDto | None:
    cik_candidates = _extract_cik_candidates(candidates)
    params = (candidates, cik_candidates, cik_candidates, candidates)
    cur.execute(_ISSUER_BASIC_INFO_SQL, params)
    row = cur.fetchone()
    if not row or not isinstance(row, dict):
        return None
    return IssuerBasicInfoDto(
        canonical_name=row.get("canonical_name"),
        primary_ticker=row.get("primary_ticker"),
        primary_exchange=row.get("primary_exchange"),
        cik=row.get("cik"),
        sic=row.get("sic"),
        sic_description=row.get("sic_description"),
        sector_gics_or_sic=row.get("sector_gics_or_sic"),
        fiscal_year_end=row.get("fiscal_year_end"),
        state_of_incorporation=row.get("state_of_incorporation"),
        entity_type=row.get("entity_type"),
        market_cap=row.get("market_cap"),
        market_cap_confidence=row.get("market_cap_confidence"),
        shares_outstanding=row.get("shares_outstanding"),
        close_price=row.get("close_price"),
        as_of_cutoff=row.get("as_of_cutoff"),
    )


_PEG_NODE_TARGETS: dict[str, tuple[str, str]] = {
    "consensus": ("peg_consensus", "growth_convention_unsourced:analyst_consensus"),
    "geometric_cagr": ("peg_geometric_cagr", "insufficient_earnings_history"),
    "guidance": ("peg_guidance", "growth_convention_unsourced:company_guidance"),
}


def _fetch_company_decision_from_cursor(
    cur: Any,
    candidates: list[str],
    legacy_by_entity: dict[str, str],
) -> dict[str, Any] | None:
    cur.execute(_COMPANY_DECISION_SQL, (candidates,))
    decision = cur.fetchone()
    if decision and decision.get("issuer_id") in legacy_by_entity:
        return {**decision, "issuer_id": legacy_by_entity[str(decision["issuer_id"])]}
    return dict(decision) if decision else None


def _fetch_company_themes_from_cursor(cur: Any, candidates: list[str]) -> list[dict[str, Any]]:
    cur.execute(
        f"""
        select theme_id, theme, theme_share, in_theme_revenue, consolidated_revenue,
               segments, confidence, availability_status, reason_codes, source_evidence_status
        from (
          select distinct on (p.theme_id)
                 p.theme_id, p.theme, p.theme_share::text as theme_share,
                 p.theme_share as raw_share, p.in_theme_revenue::text as in_theme_revenue,
                 p.consolidated_revenue::text as consolidated_revenue, p.segments,
                 p.confidence::text as confidence,
                 coalesce(p.availability_status, 'unavailable') as availability_status,
                 p.reason_codes, p.source_evidence_status
          from mart.issuer_theme_purity p
          where p.issuer_id = any(%s::text[])
            and p.partition_id is not null
            and {served_run_predicate("p.run_id")}
          order by p.theme_id, p.cutoff desc, p.created_at desc
        ) latest_per_theme
        order by raw_share desc nulls last, theme asc
        """,
        (candidates,),
    )
    return [{**r, "reason_codes": list(r.get("reason_codes") or ())} for r in cur.fetchall()]


def _apply_entity_peg_convention(
    decisions: list[StrategyDecisionItemDto],
    node_values: list[TraceNodeValueDto],
    convention: str | None,
) -> list[StrategyDecisionItemDto]:
    norm = normalize_peg_convention(convention)
    if not decisions or norm not in _PEG_NODE_TARGETS:
        return decisions
    d = decisions[0]
    target_key, fallback_reason = _PEG_NODE_TARGETS[norm]
    rank_key = f"{target_key}_rank"
    node = next((n for n in node_values if n.node_key == target_key), None)
    node_rank = next((n for n in node_values if n.node_key == rank_key and n.value is not None), None)
    if node is not None and node.value is not None:
        return [
            d.model_copy(
                update={
                    "peg": node.value,
                    "peg_rank": int(Decimal(node_rank.value)) if node_rank and node_rank.value else None,
                    "peg_reason_codes": [],
                }
            ),
            *decisions[1:],
        ]
    reasons = list(node.reason_codes) if node is not None and node.reason_codes else [fallback_reason]
    return [
        d.model_copy(
            update={
                "peg": None,
                "peg_rank": None,
                "peg_reason_codes": reasons,
            }
        ),
        *decisions[1:],
    ]


def _build_entity_peg_conventions(
    decision_row: dict[str, Any] | None,
    node_values: list[TraceNodeValueDto],
) -> dict[str, PegConventionCellDto]:
    out: dict[str, PegConventionCellDto] = {
        "historical_cagr": PegConventionCellDto(
            convention="historical_cagr",
            label=PEG_CONVENTION_DISPLAY_LABELS["historical_cagr"],
            peg=_opt_str(decision_row, "peg"),
            peg_rank=_opt_int(decision_row, "peg_rank"),
            reason_codes=[str(c) for c in ((decision_row or {}).get("peg_reason_codes") or ())],
        )
    }
    for conv, (target_key, fallback_reason) in _PEG_NODE_TARGETS.items():
        rank_key = f"{target_key}_rank"
        node = next((n for n in node_values if n.node_key == target_key), None)
        node_rank = next((n for n in node_values if n.node_key == rank_key and n.value is not None), None)
        if node is not None and node.value is not None:
            rank_int: int | None = None
            if node_rank and node_rank.value:
                try:
                    rank_int = int(Decimal(node_rank.value))
                except (ValueError, ArithmeticError):
                    rank_int = None
            out[conv] = PegConventionCellDto(
                convention=conv,
                label=PEG_CONVENTION_DISPLAY_LABELS[conv],
                peg=node.value,
                peg_rank=rank_int,
                reason_codes=[],
            )
        else:
            reasons = list(node.reason_codes) if node is not None and node.reason_codes else [fallback_reason]
            out[conv] = PegConventionCellDto(
                convention=conv,
                label=PEG_CONVENTION_DISPLAY_LABELS[conv],
                peg=None,
                peg_rank=None,
                reason_codes=reasons,
            )
    return out


def _build_entity_factor_forest(
    *,
    decision: StrategyDecisionItemDto | None,
    node_values: list[TraceNodeValueDto],
    basic_info: IssuerBasicInfoDto | None,
) -> tuple[list[FactorTreeDto], list[FactorCategoryGroupDto]]:
    """Build multi-tree recursive computation forest in pure Python from already-fetched entity queries."""
    latest_by_key: dict[str, TraceNodeValueDto] = {}
    history_counts: dict[str, int] = {}
    unit_map: dict[str, str | None] = {}
    for n in node_values:
        history_counts[n.node_key] = history_counts.get(n.node_key, 0) + 1
        unit_map.setdefault(n.node_key, n.unit)
        if n.node_key not in latest_by_key:
            latest_by_key[n.node_key] = n

    composite_values: dict[str, tuple[str | None, str | None, str, list[str]]] = {}
    if decision is not None:
        d_avail = decision.availability
        d_conf = decision.confidence
        d_cut = decision.cutoff_at[:10] if decision.cutoff_at else None
        composite_values.update(
            {
                "valuation_gap": (decision.valuation_gap, d_cut, d_avail, []),
                "tier": (decision.tier, d_cut, "available" if decision.tier else "unavailable", []),
                "outcome": (decision.outcome, d_cut, "available", []),
                "valuation_basis": (decision.valuation_basis, d_cut, "available" if decision.valuation_basis else "unavailable", []),
                "current_multiple": (decision.current_multiple, d_cut, "available" if decision.current_multiple else "unavailable", []),
                "target_multiple": (decision.target_multiple, d_cut, "available" if decision.target_multiple else "unavailable", []),
                "target_weight": (decision.target_weight, d_cut, "available" if decision.target_weight else "unavailable", []),
                "capital_adjusted_labor_efficiency": (
                    decision.capital_adjusted_labor_efficiency,
                    d_cut,
                    "available" if decision.capital_adjusted_labor_efficiency else "unavailable",
                    [],
                ),
                "peg": (
                    decision.peg,
                    d_cut,
                    "available" if decision.peg else "unavailable",
                    list(decision.peg_reason_codes or ()),
                ),
                "confidence": (d_conf, d_cut, "available" if d_conf else "unavailable", []),
            }
        )
        if decision.current_price_to_sales is not None:
            composite_values.setdefault("price_to_sales", (decision.current_price_to_sales, d_cut, "available", []))
        if decision.current_price_to_gross_profit is not None:
            composite_values.setdefault(
                "price_to_gross_profit", (decision.current_price_to_gross_profit, d_cut, "available", [])
            )
    if basic_info is not None:
        b_cut = basic_info.as_of_cutoff[:10] if basic_info.as_of_cutoff else None
        if basic_info.market_cap and "market_cap" not in latest_by_key:
            composite_values.setdefault("market_cap", (basic_info.market_cap, b_cut, "available", []))
        if basic_info.shares_outstanding and "shares_outstanding" not in latest_by_key:
            composite_values.setdefault("shares_outstanding", (basic_info.shares_outstanding, b_cut, "available", []))
        if basic_info.close_price and "price" not in latest_by_key:
            composite_values.setdefault("price", (basic_info.close_price, b_cut, "available", []))

    visited_keys: set[str] = set()

    def _build_node(key: str, *, stack: frozenset[str] = frozenset()) -> FactorForestNodeDto:
        visited_keys.add(key)
        node = latest_by_key.get(key)
        entry = resolve_factor_catalog_entry(key, unit=node.unit if node else None)
        comp = composite_values.get(key)
        if comp is not None and (node is None or key in {"valuation_gap", "tier", "outcome", "current_multiple", "target_multiple", "target_weight", "peg", "confidence", "capital_adjusted_labor_efficiency"}):
            val, period, avail, reasons = comp
            conf = decision.confidence if decision else None
            unit = node.unit if node else None
        elif node is not None:
            val, period, avail, reasons = node.value, node.period, node.availability_status, list(node.reason_codes)
            conf = node.confidence
            unit = node.unit
        elif comp is not None:
            val, period, avail, reasons = comp
            conf = basic_info.market_cap_confidence if (key == "market_cap" and basic_info) else (decision.confidence if decision else None)
            unit = None
        else:
            val, period, avail, reasons, conf, unit = None, None, "unavailable", [], None, None

        children_dtos: list[FactorForestNodeDto] = []
        if key not in stack:
            next_stack = stack | {key}
            for child_key in entry.children:
                if child_key in next_stack:
                    continue
                children_dtos.append(_build_node(child_key, stack=next_stack))
        return FactorForestNodeDto(
            node_key=key,
            label=entry.label,
            short_label=entry.short_label,
            category_id=entry.category_id,
            tags=list(entry.tags),
            node_kind=entry.node_kind.value,
            value_kind=entry.value_kind.value,
            value=val,
            unit=unit,
            period=period,
            confidence=conf,
            availability_status=avail,
            reason_codes=reasons,
            formula_op=entry.formula_op,
            formula_display=entry.formula_display,
            rankable=entry.rankable,
            history_periods_count=history_counts.get(key, 0),
            children=children_dtos,
        )

    def _count_tree(roots: list[FactorForestNodeDto]) -> tuple[int, int]:
        total = 0
        avail = 0
        seen_local: set[str] = set()

        def _walk(n: FactorForestNodeDto) -> None:
            nonlocal total, avail
            if n.node_key not in seen_local:
                seen_local.add(n.node_key)
                total += 1
                if n.value is not None:
                    avail += 1
            for ch in n.children:
                _walk(ch)

        for r in roots:
            _walk(r)
        return total, avail

    active_metric = (decision.labor_efficiency_metric or "") if decision else ""
    trees: list[FactorTreeDto] = []
    for tpl in FOREST_TREE_TEMPLATES:
        roots = [_build_node(rk) for rk in tpl.root_keys]
        if tpl.tree_key == "fundamentals_and_scale":
            extras = [
                k
                for k in sorted(latest_by_key.keys())
                if k not in visited_keys and not k.endswith("_rank")
            ]
            for ek in extras:
                roots.append(_build_node(ek))
        t_total, t_avail = _count_tree(roots)
        applicable = True
        note = tpl.applicability_note
        if tpl.tree_key == "gppe_banking_tce":
            applicable = active_metric == "gppe_banking_tce_v1" or t_avail > 0
            note = "Active branch" if active_metric == "gppe_banking_tce_v1" else "Financial institutions only"
        elif tpl.tree_key == "gppe_uniform" and active_metric == "gppe_uniform_charge_v0":
            note = "Active branch"
        trees.append(
            FactorTreeDto(
                tree_key=tpl.tree_key,
                title=tpl.title,
                subtitle=tpl.subtitle,
                category_id=tpl.category_id,
                applicable=applicable,
                applicability_note=note,
                node_count=t_total,
                available_count=t_avail,
                roots=roots,
            )
        )

    groups = build_factor_catalog_groups(unit_map, include_non_rankable=True)
    return trees, groups


def get_entity_detail(
    context: AccessContext,
    *,
    issuer_id: str,
    convention: str | None = None,
    database_url: str | None = None,
) -> EntityDetailResponse:
    del context

    def _q(cur: Any) -> EntityDetailResponse:
        cand, legacy_by_entity = resolve_issuer_identity_from_cursor(cur, issuer_id)
        display_map = _fetch_issuer_display_map_from_cursor(cur, issuer_id, cand, legacy_by_entity)
        basic_info = _fetch_issuer_basic_info_from_cursor(cur, cand)
        decision_row = _fetch_company_decision_from_cursor(cur, cand, legacy_by_entity)
        decisions = [_decision_row_to_dto(decision_row, display_map=display_map)] if decision_row else []
        node_values = _fetch_trace_nodes_from_cursor(cur, cand)
        peg_conventions = _build_entity_peg_conventions(decision_row, node_values)
        decisions = _apply_entity_peg_convention(decisions, node_values, convention)
        factor_forest, factor_groups = _build_entity_factor_forest(
            decision=decisions[0] if decisions else None,
            node_values=node_values,
            basic_info=basic_info,
        )
        themes = _fetch_company_themes_from_cursor(cur, cand)
        sc_row = _fetch_module_row_from_cursor(cur, _SUPPLY_CHAIN_BY_IDS_SQL, cand)
        ar_row = _fetch_module_row_from_cursor(cur, _ANALYST_RATINGS_BY_IDS_SQL, cand)
        supply = SupplyChainExposure.model_validate(sc_row) if sc_row else None
        ratings = AnalystRatings.model_validate(ar_row) if ar_row else None
        head_governed = bool(decision_row.get("head_governed")) if decision_row else False
        head_age = (
            float(decision_row["head_age_hours"])
            if decision_row and decision_row.get("head_age_hours") is not None
            else None
        )
        head_limit = (
            float(decision_row["head_limit_hours"])
            if decision_row and decision_row.get("head_limit_hours") is not None
            else None
        )
        head_fresh = (
            str(decision_row["head_freshness"])
            if decision_row and decision_row.get("head_freshness") is not None
            else None
        )
        cutoff_val = (
            decisions[0].cutoff_at
            if decisions and decisions[0].cutoff_at
            else (basic_info.as_of_cutoff if basic_info else None)
        )
        return EntityDetailResponse(
            issuer_id=issuer_id,
            label=_display_label(issuer_id, display_map),
            governed=head_governed,
            head_age_hours=head_age,
            head_limit_hours=head_limit,
            head_freshness=head_fresh,
            cutoff_at=cutoff_val,
            basic_info=basic_info,
            decisions=decisions,
            node_values=node_values,
            themes=themes,
            analyst_ratings=ratings,
            supply_chain_exposure=supply,
            display_map=public_display_map(display_map),
            peg_conventions=peg_conventions,
            factor_forest=factor_forest,
            factor_groups=factor_groups,
        )

    return with_mart_readonly(_q, database_url=database_url)


def load_supply_chain_exposure(
    *, issuer_id: str, database_url: str | None = None
) -> SupplyChainExposure | IssuerModuleUnavailable:
    def _q(cur: Any) -> dict[str, Any] | None:
        candidates, _ = resolve_issuer_identity_from_cursor(cur, issuer_id)
        return _fetch_module_row_from_cursor(cur, _SUPPLY_CHAIN_BY_IDS_SQL, candidates)

    row = with_mart_readonly(_q, database_url=database_url)
    return (
        SupplyChainExposure.model_validate(row)
        if row is not None
        else IssuerModuleUnavailable(issuer_id=issuer_id, module="supply_chain_exposure")
    )


def load_analyst_ratings(
    *, issuer_id: str, database_url: str | None = None
) -> AnalystRatings | IssuerModuleUnavailable:
    def _q(cur: Any) -> dict[str, Any] | None:
        candidates, _ = resolve_issuer_identity_from_cursor(cur, issuer_id)
        return _fetch_module_row_from_cursor(cur, _ANALYST_RATINGS_BY_IDS_SQL, candidates)

    row = with_mart_readonly(_q, database_url=database_url)
    return (
        AnalystRatings.model_validate(row)
        if row is not None
        else IssuerModuleUnavailable(issuer_id=issuer_id, module="analyst_ratings")
    )


def get_themes_overview(
    *,
    theme_id: str | None = None,
    limit: int | None = None,
    database_url: str | None = None,
) -> ThemesResponse:
    slug_filter = normalize_theme_slug(theme_id) if theme_id else None
    raw_filter = theme_id.strip().lower() if theme_id else None

    def _q(cur: Any) -> ThemesResponse:
        cur.execute(THEME_LATEST_RUN_SQL)
        head = cur.fetchone()
        if not head or not head.get("run_id"):
            return ThemesResponse()
        display_map = load_entity_display_items_from_cursor(cur)
        run_id = str(head["run_id"])
        cur.execute(
            f"select count(*)::int as unvisited from mart.issuer_theme_purity p "
            f"where p.run_id = %s and p.partition_id is null and {served_run_predicate('p.run_id')}",
            (run_id,),
        )
        unvisited_row = cur.fetchone()
        unvisited_count = int(unvisited_row["unvisited"]) if unvisited_row and unvisited_row.get("unvisited") else 0
        cur.execute(THEME_ROWS_SQL, (run_id,))
        groups: dict[str, ThemePurityGroupDto] = {}
        for r in cur.fetchall():
            tid = str(r["theme_id"])
            tname = str(r["theme"])
            if raw_filter and tid.lower() != raw_filter and tid != slug_filter and tname.lower() != raw_filter:
                continue
            group = groups.get(tid)
            if group is None:
                group = ThemePurityGroupDto(
                    theme_id=tid,
                    theme=tname,
                    definition_version=str(r["definition_version"]),
                    definition_sha256=str(r["definition_sha256"]),
                    cutoff=str(r["cutoff"]),
                    run_id=run_id,
                )
                groups[tid] = group
            if limit is not None and len(group.rows) >= limit:
                continue
            iid = str(r["issuer_id"])
            group.rows.append(
                ThemePurityRowDto(
                    issuer_id=iid,
                    label=_display_label(iid, display_map),
                    theme_share=r.get("theme_share"),
                    consolidated_revenue=str(r.get("consolidated_revenue") or "0"),
                    in_theme_revenue=str(r.get("in_theme_revenue") or "0"),
                    out_of_theme_revenue=str(r.get("out_of_theme_revenue") or "0"),
                    unclassified_revenue=str(r.get("unclassified_revenue") or "0"),
                    partition_residual=str(r.get("partition_residual") or "0"),
                    segments=r.get("segments"),
                    confidence=r.get("confidence"),
                    reason_codes=list(r.get("reason_codes") or ()),
                    extractor=str(r.get("extractor") or ""),
                    availability_status=str(r.get("availability_status") or "unavailable"),
                    source_evidence_status=str(r.get("source_evidence_status") or ""),
                    period_end=str(r.get("period_end") or ""),
                )
            )
        raw_cutoff = head.get("cutoff")
        cutoff_str = (
            raw_cutoff.isoformat() if hasattr(raw_cutoff, "isoformat") else (str(raw_cutoff) if raw_cutoff else None)
        )
        head_meta = resolve_governed_head_meta(cur, run_id=run_id)
        return ThemesResponse(
            groups=list(groups.values()),
            unvisited_count=unvisited_count,
            cutoff_at=cutoff_str,
            **head_meta,
        )

    return with_mart_readonly(_q, database_url=database_url)


def get_fund_valuations(*, fund_id: str | None = None, database_url: str | None = None) -> FundValuationsResponse:
    lines_sql = """
      with params as (
        select %s::text as join_run_id
      ), vintage as materialized (
        select v.fund_id, coalesce(v.fund_name, v.fund_id) as fund_name,
               ei_fund.legacy_id as fund_legacy_id,
               ei_fund.current_ticker as fund_ticker,
               to_char(v.report_period, 'YYYY-MM-DD') as report_period,
               v.holding_name, v.ticker, v.percent_of_net_assets, v.listing_id,
               coalesce(
                 lpad(nullif(ltrim(ei_v.cik, '0'), ''), 10, '0'),
                 lpad(substring(v.issuer_entity from '^(?:issuer|company):cik:0*([0-9]+)$'), 10, '0')
               ) as issuer_cik
        from mart.fund_holdings_valuation_by_run v
        cross join params p
        left join mart.entity_identity ei_fund on ei_fund.entity_id::text = v.fund_id
        left join mart.entity_identity ei_v on ei_v.entity_id::text = v.issuer_entity
        where v.run_id = p.join_run_id
      ), served_runs as materialized (
        select sh.run_id,
               max(sh.advanced_at) as advanced_at
        from mart.served_head sh
        join mart.served_artifact sa on sa.artifact_key = sh.artifact_key
        where sh.run_id is not null
          and sa.served_to = 'consumers'
        group by sh.run_id
      ), target_runs as materialized (
        select sr.run_id, sr.advanced_at,
               case when sr.run_id = p.join_run_id then 0 else 1 end as priority_rank
        from served_runs sr
        cross join params p
        union all
        select p.join_run_id as run_id, null::timestamptz as advanced_at, 0 as priority_rank
        from params p
        where not exists (select 1 from served_runs sr where sr.run_id = p.join_run_id)
      ), decisions as materialized (
        select coalesce(ei.listing_id, d.issuer_id) as listing_id,
               coalesce(
                 lpad(nullif(ltrim(ei.cik, '0'), ''), 10, '0'),
                 lpad(substring(d.issuer_id from '^(?:issuer|company):cik:0*([0-9]+)$'), 10, '0')
               ) as issuer_cik,
               d.current_price_to_sales as current_ps,
               d.target_price_to_sales as target_ps_midpoint,
               d.current_price_to_gross_profit as current_pgp,
               d.target_price_to_gross_profit as target_pgp_midpoint,
               d.valuation_gap, d.tier, d.outcome as availability,
               tr.priority_rank,
               coalesce(tr.advanced_at, d.cutoff_at) as sort_at,
               d.cutoff_at,
               d.strategy_run_id
        from target_runs tr
        join mart.strategy_run_capture scope on scope.capture_run_id = tr.run_id
        join mart.strategy_decisions d on d.strategy_run_id = scope.strategy_run_id
        left join mart.entity_identity ei on ei.entity_id::text = d.issuer_id
      ), by_listing as materialized (
        select distinct on (listing_id)
               listing_id, current_ps, target_ps_midpoint, current_pgp, target_pgp_midpoint,
               valuation_gap, tier, availability,
               priority_rank, sort_at, cutoff_at, strategy_run_id
        from decisions
        where listing_id is not null
        order by listing_id, priority_rank asc, sort_at desc nulls last, cutoff_at desc nulls last, strategy_run_id desc
      ), by_cik as materialized (
        select distinct on (issuer_cik)
               issuer_cik, current_ps, target_ps_midpoint, current_pgp, target_pgp_midpoint,
               valuation_gap, tier, availability,
               priority_rank, sort_at, cutoff_at, strategy_run_id
        from decisions
        where issuer_cik is not null
        order by issuer_cik, priority_rank asc, sort_at desc nulls last, cutoff_at desc nulls last, strategy_run_id desc
      )
      select v.fund_id, v.fund_name, v.fund_legacy_id, v.fund_ticker, v.report_period, v.holding_name, v.ticker,
             v.percent_of_net_assets::text as weight_pct,
             r.current_ps::text, r.target_ps_midpoint::text,
             r.current_pgp::text, r.target_pgp_midpoint::text,
             r.valuation_gap::text, r.tier, r.availability
      from vintage v
      left join by_listing rl on v.listing_id is not null and rl.listing_id = v.listing_id
      left join by_cik rc on v.issuer_cik is not null and rc.issuer_cik = v.issuer_cik
      cross join lateral (
        select
          case when pick.use_rl then rl.current_ps else rc.current_ps end as current_ps,
          case when pick.use_rl then rl.target_ps_midpoint else rc.target_ps_midpoint end as target_ps_midpoint,
          case when pick.use_rl then rl.current_pgp else rc.current_pgp end as current_pgp,
          case when pick.use_rl then rl.target_pgp_midpoint else rc.target_pgp_midpoint end as target_pgp_midpoint,
          case when pick.use_rl then rl.valuation_gap else rc.valuation_gap end as valuation_gap,
          case when pick.use_rl then rl.tier else rc.tier end as tier,
          case when pick.use_rl then rl.availability else rc.availability end as availability
        from (
          select (
            rl.strategy_run_id is not null
            and (rc.strategy_run_id is null or rl.priority_rank <= rc.priority_rank)
          ) as use_rl
        ) pick
      ) r
      order by v.fund_id, v.percent_of_net_assets desc nulls last, v.holding_name
    """
    consolidation_sql = f"""
      select {_FUND_VIRTUAL_COLS}
      from mart.fund_virtual_company f where f.run_id = %s
    """
    coverage_sql = """
      select fund_id,
             total_weight_pct::text as total_weight_pct,
             resolved_weight_pct::text as resolved_weight_pct
      from mart.fund_holdings_coverage_by_run
      where run_id = %s
    """

    def _q(cur: Any) -> FundValuationsResponse:
        run_id, _ = resolve_governed_head_run_id(cur, _id_prefix_like("fund_consolidation"))
        join_run_id = run_id or "capture-run:none"
        cur.execute(lines_sql, (join_run_id,))
        line_rows = cur.fetchall()
        cur.execute(consolidation_sql, (join_run_id,))
        consol = {str(r["fund_id"]): dict(r) for r in cur.fetchall()}
        cur.execute(coverage_sql, (join_run_id,))
        cov = {str(r["fund_id"]): dict(r) for r in cur.fetchall()}
        by_fund: dict[str, FundValuationDto] = {}
        fund_aliases: dict[str, tuple[str, str]] = {}
        for r in line_rows:
            fid = str(r["fund_id"])
            if fid not in fund_aliases:
                fund_aliases[fid] = (
                    str(r.get("fund_legacy_id") or "").upper(),
                    str(r.get("fund_ticker") or "").upper(),
                )
            fund = by_fund.get(fid)
            if fund is None:
                c = consol.get(fid, {})
                cv = cov.get(fid, {})
                fund = FundValuationDto(
                    fund_id=fid,
                    fund_name=str(r["fund_name"]),
                    report_period=str(r["report_period"]),
                    run_id=run_id,
                    valued_weight_pct=str(c.get("valued_weight_pct") or "0.00"),
                    resolved_weight_pct=str(cv.get("resolved_weight_pct") or "0.00"),
                    total_weight_pct=str(cv.get("total_weight_pct") or "0.00"),
                    weighted_gap=c.get("weighted_valuation_gap"),
                    weighted_gap_basis=c.get("valuation_basis"),
                    virtual_revenue=c.get("virtual_revenue"),
                    virtual_gross_profit=c.get("virtual_gross_profit"),
                    virtual_employees=c.get("virtual_employees"),
                    virtual_gppe=c.get("virtual_gppe"),
                    confidence=c.get("confidence"),
                    availability_status=c.get("availability_status"),
                    source_evidence_status=c.get("source_evidence_status"),
                    reason_codes=list(c.get("reason_codes") or ()),
                )
                by_fund[fid] = fund
            fund.lines.append(
                ValuedHoldingRowDto(
                    holding_name=str(r["holding_name"]),
                    ticker=r.get("ticker"),
                    weight_pct=r.get("weight_pct"),
                    current_ps=r.get("current_ps"),
                    target_ps_midpoint=r.get("target_ps_midpoint"),
                    current_pgp=r.get("current_pgp"),
                    target_pgp_midpoint=r.get("target_pgp_midpoint"),
                    valuation_gap=r.get("valuation_gap"),
                    tier=r.get("tier"),
                    availability=r.get("availability"),
                )
            )
        funds = sorted(by_fund.values(), key=lambda f: f.fund_name)
        if fund_id:
            candidates = resolve_fund_resolution_candidates(fund_id)
            token = candidates["upper_token"]
            clean = candidates["clean_upper"]
            series = candidates["series_candidate"].upper()
            funds = [
                f
                for f in funds
                if f.fund_id.upper() in {clean, series}
                or token in f.fund_id.upper()
                or token in f.fund_name.upper()
                or fund_aliases.get(f.fund_id, ("", ""))[0] in {clean, series}
                or (token and fund_aliases.get(f.fund_id, ("", ""))[1] == token)
                or (token and token in fund_aliases.get(f.fund_id, ("", ""))[0])
            ]
        head_meta = (
            resolve_governed_head_meta(cur, run_id=run_id)
            if run_id
            else {"governed": False, "head_age_hours": None, "head_limit_hours": None, "head_freshness": None}
        )
        cutoff_str = max((f.report_period for f in funds if f.report_period), default=None)
        return FundValuationsResponse(funds=funds, cutoff_at=cutoff_str, **head_meta)

    return with_mart_readonly(_q, database_url=database_url)


def normalize_theme_slug(theme_id: str) -> str:
    slug = theme_id.strip().lower().replace("_", "-").replace(" ", "-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug


def resolve_fund_resolution_candidates(fund_id: str) -> dict[str, Any]:
    clean_id = fund_id.strip()
    token = clean_id.split(":")[-1].split("/")[-1].strip()
    upper_token, lower_token = token.upper(), token.lower()
    return {
        "clean_id": clean_id,
        "series_candidate": clean_id if clean_id.lower().startswith("etf:series:") else f"etf:series:{upper_token}",
        "upper_token": upper_token,
        "clean_upper": clean_id.upper(),
        "name_pattern": f"%{lower_token}%" if len(lower_token) >= 2 else "",
    }


__all__ = [
    "AnalystRatings",
    "EntityDetailResponse",
    "FundValuationDto",
    "FundValuationsResponse",
    "IssuerModuleUnavailable",
    "SupplyChainExposure",
    "THEME_LATEST_RUN_SQL",
    "THEME_ROWS_SQL",
    "ThemePurityGroupDto",
    "ThemePurityRowDto",
    "ThemesResponse",
    "TraceNodeValueDto",
    "TraceResponse",
    "ValuedHoldingRowDto",
    "get_entity_detail",
    "get_fund_valuations",
    "get_themes_overview",
    "get_trace",
    "load_analyst_ratings",
    "load_supply_chain_exposure",
    "normalize_theme_slug",
    "resolve_fund_resolution_candidates",
]
