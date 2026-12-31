"""Shared read-only `mart` DTOs and helpers for domain services (zero sibling service imports)."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field
from truealpha_contracts.environment_contract import UnknownUniverse, load_environment_contract
from truealpha_contracts.metrics import (
    FACTOR_CATALOG,
    FACTOR_CATEGORIES,
    FactorCatalogEntry,
    resolve_factor_catalog_entry,
)
from truealpha_contracts.strategy import ExclusionReason
from truealpha_contracts.universes import id_prefix_like, universes_with_role
from truealpha_runtime.issuer_modules_mart import (
    ENTITY_DISPLAY_SQL,
    _display_keys_for_row,
)
from truealpha_runtime.research_report_mart import POINTER_HEAD_SQL

from llm_service.services._db import with_mart_readonly  # noqa: F401 - kept for shared mart callers

DASHBOARD_STRATEGY_ID = "large_model_value_v0"

EXCLUSION_LABELS: dict[str, str] = {
    reason.value: reason.value.replace("_", " ").capitalize() for reason in ExclusionReason
}

WIDE_PANEL_INPUT_KEYS: tuple[str, ...] = (
    "gross_profit",
    "pre_provision_profit",
    "revenue_total",
    "total_assets",
    "stockholders_equity",
    "tangible_common_equity",
    "employees_total",
    "last_close",
    "shares_outstanding",
)
GPPE_VARIANT_KEYS: tuple[str, ...] = (
    "gppe_uniform_charge_v0",
    "gppe_banking_tce_v1",
    "gppe_operating_financial_v1",
)
RANKING_PANEL_INPUT_KEYS: tuple[str, ...] = (
    "operating_gross_profit",
    "capital_adjusted_gross_profit",
    "tangible_common_equity",
    "total_gross_return",
    "employees_total",
)

_PANEL_NODE_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "revenue_total": ("revenue_total", "revenue"),
    "last_close": ("last_close", "price"),
}
_PRESERVED_AVAILABILITY_STATUSES = frozenset({"not_applicable", "low_confidence", "stale", "error"})


class EntityDisplayItem(BaseModel):
    issuer_id: str
    ticker: str
    display_name: str | None = None
    label: str


class WidePanelCellDto(BaseModel):
    node_key: str
    period: str | None = None
    value: str | None = None
    confidence: str | None = None
    availability: str = "unavailable"


class FactorCatalogItemDto(BaseModel):
    key: str
    label: str
    short_label: str
    category_id: str
    tags: list[str] = Field(default_factory=list)
    node_kind: str
    value_kind: str
    default_sort: str = "desc"
    rankable: bool = True
    formula_op: str | None = None
    formula_display: str | None = None
    unit: str | None = None
    is_materialized: bool = True
    description: str = ""


class FactorCategoryGroupDto(BaseModel):
    category_id: str
    label: str
    short_label: str
    order: int
    description: str
    factors: list[FactorCatalogItemDto] = Field(default_factory=list)


class PegConventionCellDto(BaseModel):
    convention: str
    label: str
    peg: str | None = None
    peg_rank: int | None = None
    reason_codes: list[str] = Field(default_factory=list)


PEG_CONVENTION_DISPLAY_LABELS: dict[str, str] = {
    "historical_cagr": "Historical CAGR",
    "consensus": "Analyst Consensus",
    "geometric_cagr": "3Y Geometric CAGR",
    "guidance": "Company Guidance",
}
PEG_PANEL_KEYS: tuple[str, ...] = (
    "peg_consensus",
    "peg_consensus_rank",
    "peg_geometric_cagr",
    "peg_geometric_cagr_rank",
    "peg_guidance",
    "peg_guidance_rank",
)


def entry_to_catalog_dto(
    entry: FactorCatalogEntry,
    *,
    unit: str | None = None,
    is_materialized: bool = True,
) -> FactorCatalogItemDto:
    return FactorCatalogItemDto(
        key=entry.key,
        label=entry.label,
        short_label=entry.short_label,
        category_id=entry.category_id,
        tags=list(entry.tags),
        node_kind=entry.node_kind.value,
        value_kind=entry.value_kind.value,
        default_sort=entry.default_sort,
        rankable=entry.rankable,
        formula_op=entry.formula_op,
        formula_display=entry.formula_display,
        unit=unit,
        is_materialized=is_materialized,
        description=entry.description,
    )


def build_factor_catalog_groups(
    materialized_units: dict[str, str | None],
    *,
    include_non_rankable: bool = False,
) -> list[FactorCategoryGroupDto]:
    """Group canonical + dynamically discovered `mart.metric_node_values` keys into taxonomy categories."""
    composite_always = {
        "strategy_rank",
        "valuation_gap",
        "current_multiple",
        "target_multiple",
        "target_weight",
        "capital_adjusted_labor_efficiency",
        "peg",
        "confidence",
    }
    if include_non_rankable:
        composite_always.update({"tier", "outcome", "valuation_basis"})

    ordered_keys = list(dict.fromkeys([*FACTOR_CATALOG.keys(), *sorted(materialized_units.keys())]))
    buckets: dict[str, list[FactorCatalogItemDto]] = {c.category_id: [] for c in FACTOR_CATEGORIES}
    for key in ordered_keys:
        if key.endswith("_rank") and key in {"peg_consensus_rank", "peg_geometric_cagr_rank", "peg_guidance_rank"}:
            continue
        is_mat = key in materialized_units or key in composite_always
        if not is_mat and key not in FACTOR_CATALOG:
            continue
        entry = resolve_factor_catalog_entry(key, unit=materialized_units.get(key))
        if not include_non_rankable and not entry.rankable:
            continue
        if not is_mat and entry.node_kind.value not in {"composite", "derived"}:
            continue
        buckets.setdefault(entry.category_id, []).append(
            entry_to_catalog_dto(entry, unit=materialized_units.get(key), is_materialized=is_mat)
        )

    out: list[FactorCategoryGroupDto] = []
    for cat in sorted(FACTOR_CATEGORIES, key=lambda c: c.order):
        factors = buckets.get(cat.category_id) or []
        if not factors:
            continue
        out.append(
            FactorCategoryGroupDto(
                category_id=cat.category_id,
                label=cat.label,
                short_label=cat.short_label,
                order=cat.order,
                description=cat.description,
                factors=factors,
            )
        )
    return out


class HeadFreshnessMixin(BaseModel):
    governed: bool = False
    head_age_hours: float | None = None
    head_limit_hours: float | None = None
    head_freshness: str | None = None
    cutoff_at: str | None = None


class DecisionProvenanceDto(BaseModel):
    operating_period_end: str | None = None
    revenue_period_end: str | None = None
    shares_period_end: str | None = None
    universe_id: str | None = None
    universe_version: str | None = None
    universe_sha256: str | None = None
    gppe_definition_sha256: str | None = None
    tier_definition_sha256: str | None = None


class StrategyDecisionItemDto(BaseModel):
    issuer_id: str
    label: str
    cutoff_at: str
    outcome: str
    eligible: bool
    tier: str | None = None
    capital_adjusted_labor_efficiency: str | None = None
    labor_efficiency_metric: str | None = None
    current_price_to_sales: str | None = None
    target_price_to_sales: str | None = None
    current_price_to_gross_profit: str | None = None
    target_price_to_gross_profit: str | None = None
    valuation_basis: str | None = None
    current_multiple: str | None = None
    target_multiple: str | None = None
    valuation_gap: str | None = None
    confidence: str | None = None
    exclusion_reason: str | None = None
    exclusion_label: str | None = None
    rank: int | None = None
    target_weight: str | None = None
    peg: str | None = None
    peg_rank: int | None = None
    availability: str = "unavailable"
    source_evidence_status: str | None = None
    peg_reason_codes: list[str] = Field(default_factory=list)
    trace_id: str = ""
    gppe_variants: dict[str, WidePanelCellDto | None] = Field(default_factory=dict)
    panel_inputs: dict[str, WidePanelCellDto | None] = Field(default_factory=dict)
    active_factor: WidePanelCellDto | None = None
    peg_by_convention: dict[str, PegConventionCellDto] = Field(default_factory=dict)
    provenance: DecisionProvenanceDto = Field(default_factory=DecisionProvenanceDto)


def served_run_predicate(column: str, universe_prefix: str | None = None) -> str:
    """Require a non-withheld consumer `mart.served_head` match, failing closed when empty."""
    prefix_filter = f"starts_with(h.universe_id, '{universe_prefix}') and " if universe_prefix else ""
    return (
        f"{column} in (select h.run_id from mart.served_head h "
        f"join mart.served_artifact sa on sa.artifact_key = h.artifact_key "
        f"where {prefix_filter}h.run_id is not null and sa.served_to = 'consumers')"
    )


def resolve_governed_head_run_id(cur: Any, universe_like: str) -> tuple[str | None, str | None]:
    """Resolve the governed served run id for `universe_like`, failing closed when unavailable."""
    cur.execute(POINTER_HEAD_SQL, (universe_like,))
    row = cur.fetchone()
    if row is None:
        return None, "no served head for strategy"
    if row.get("availability") == "unavailable" or row.get("run_id") is None:
        reason = str(row.get("staleness_reason") or "").strip() or "older_than_30d"
        return None, f"head_unavailable: {reason}"
    return str(row["run_id"]), None


def resolve_governed_head_meta(cur: Any, *, run_id: str | None = None) -> dict[str, Any]:
    """Resolve consumer-served head governance and freshness fields from `mart.served_head`."""
    row: dict[str, Any] | None = None
    if run_id:
        cur.execute(
            """
            select h.run_id, h.age_hours, h.limit_hours, h.freshness
            from mart.served_head h
            join mart.served_artifact sa on sa.artifact_key = h.artifact_key
            where h.run_id = %s and sa.served_to = 'consumers'
            order by h.advanced_at desc
            limit 1
            """,
            (run_id,),
        )
        row = cur.fetchone()
    if row is None and run_id is None:
        cur.execute(
            """
            select h.run_id, h.age_hours, h.limit_hours, h.freshness
            from mart.served_head h
            join mart.served_artifact sa on sa.artifact_key = h.artifact_key
            where h.run_id is not null and sa.served_to = 'consumers'
            order by h.advanced_at desc
            limit 1
            """
        )
        row = cur.fetchone()
    if not row or not row.get("run_id"):
        return {
            "governed": False,
            "head_age_hours": None,
            "head_limit_hours": None,
            "head_freshness": None,
        }
    return {
        "governed": True,
        "head_age_hours": float(row["age_hours"]) if row.get("age_hours") is not None else None,
        "head_limit_hours": float(row["limit_hours"]) if row.get("limit_hours") is not None else None,
        "head_freshness": str(row["freshness"]) if row.get("freshness") is not None else None,
    }


def id_prefix_like_for_role(role: str) -> str:
    return id_prefix_like(universes_with_role(role)[0])  # type: ignore[arg-type]


_BARE_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def external_issuer_id_for_row(row: dict[str, Any]) -> str:
    """Resolve an external, non-UUID issuer identity from a `mart.entity_identity` display row."""
    legacy = str(row.get("legacy_id") or "").strip()
    if legacy:
        return legacy
    cik = str(row.get("cik") or "").strip()
    if cik:
        return f"issuer:cik:{cik.zfill(10)}"
    lei = str(row.get("lei") or "").strip()
    if lei:
        return f"issuer:lei:{lei}"
    return str(row.get("issuer_id") or "").strip()


def public_display_map(display_map: dict[str, EntityDisplayItem]) -> dict[str, EntityDisplayItem]:
    """Strip internal bare-UUID lookup keys before returning `display_map` across API/MCP boundaries."""
    return {k: v for k, v in display_map.items() if not _BARE_UUID_RE.match(k)}


def display_label(issuer_id: str, display_map: dict[str, EntityDisplayItem]) -> str:
    clean = issuer_id.strip()
    if item := display_map.get(issuer_id) or display_map.get(clean) or display_map.get(clean.upper()):
        return item.label
    return clean or issuer_id


def load_entity_display_items_from_cursor(cur: Any) -> dict[str, EntityDisplayItem]:
    """Load `mart.entity_identity` issuer display items indexed by canonical and legacy keys."""
    cur.execute(ENTITY_DISPLAY_SQL)
    out: dict[str, EntityDisplayItem] = {}
    for row in cur.fetchall():
        raw_issuer_id = str(row.get("issuer_id") or "").strip()
        if not raw_issuer_id:
            continue
        public_id = external_issuer_id_for_row(row) or raw_issuer_id
        ticker = str(row.get("ticker") or "").strip()
        display_name = str(row.get("display_name") or "").strip() or None
        if ticker and display_name:
            label = display_name if display_name.startswith(f"{ticker} ·") else f"{ticker} · {display_name}"
        else:
            label = ticker or display_name or public_id
        item = EntityDisplayItem(issuer_id=public_id, ticker=ticker, display_name=display_name, label=label)
        for idx, key in enumerate(_display_keys_for_row(row)):
            if idx == 0:
                out[key] = item
            else:
                out.setdefault(key, item)
        if ticker:
            out.setdefault(ticker.upper(), item)
    return out


def load_available_metric_nodes_from_cursor(
    cur: Any,
    *,
    strategy_run_id: str | None = None,
) -> dict[str, str | None]:
    """Return `{node_key: unit}` for metric nodes materialized in the scoped run."""
    if strategy_run_id:
        cur.execute(
            """
            select v.node_key, max(v.unit) as unit
            from mart.metric_node_values v
            where v.run_id in (
                select b.capture_run_id from mart.strategy_run_capture b where b.strategy_run_id = %s
            )
            group by v.node_key
            order by v.node_key
            """,
            (strategy_run_id,),
        )
    else:
        cur.execute(
            """
            select v.node_key, max(v.unit) as unit
            from mart.metric_node_values v
            where v.run_id in (
                select h.run_id from mart.served_head h
                join mart.served_artifact sa on sa.artifact_key = h.artifact_key
                where h.run_id is not null and sa.served_to = 'consumers'
            )
            group by v.node_key
            order by v.node_key
            """
        )
    out: dict[str, str | None] = {}
    for row in cur.fetchall():
        nkey = row.get("node_key")
        if isinstance(nkey, str) and nkey:
            unit = row.get("unit")
            out[nkey] = str(unit) if unit is not None else None
    return out


def load_wide_panel_from_cursor(
    cur: Any,
    node_keys: tuple[str, ...],
    *,
    universe: str | None = None,
    strategy_run_id: str | None = None,
    issuer_ids: list[str] | tuple[str, ...] | None = None,
) -> dict[str, dict[str, WidePanelCellDto]]:
    if issuer_ids is not None and not issuer_ids:
        return {}
    requested = set(node_keys)
    query_keys: list[str] = []
    seen_q: set[str] = set()
    for key in node_keys:
        for candidate in _PANEL_NODE_KEY_ALIASES.get(key, (key,)):
            if candidate not in seen_q:
                seen_q.add(candidate)
                query_keys.append(candidate)

    params: list[Any] = [query_keys]
    clean_universe = (universe or "").strip().lower()
    head_clauses = ["h.run_id is not null", "sa.served_to = 'consumers'"]
    if clean_universe and clean_universe != "all":
        try:
            universe_like = id_prefix_like(clean_universe)
        except UnknownUniverse:
            universe_like = f"{clean_universe}%"
        head_clauses.insert(0, "h.universe_id like %s")
        params.append(universe_like)
    served_clause = (
        "v.run_id in (select h.run_id from mart.served_head h "
        "join mart.served_artifact sa on sa.artifact_key = h.artifact_key "
        f"where {' and '.join(head_clauses)})"
    )
    run_scope_clause = ""
    if strategy_run_id:
        run_scope_clause = (
            "\n        and v.run_id in (select b.capture_run_id "
            "from mart.strategy_run_capture b where b.strategy_run_id = %s)"
        )
        params.append(strategy_run_id)
    issuer_scope_clause = ""
    if issuer_ids is not None:
        ids = list(issuer_ids)
        issuer_scope_clause = (
            "\n        and (v.issuer_id = any(%s::text[]) or coalesce(ei.legacy_id, v.issuer_id) = any(%s::text[]))"
        )
        params.extend((ids, ids))

    sql = f"""
      select distinct on (coalesce(ei.legacy_id, v.issuer_id), v.node_key)
             coalesce(ei.legacy_id, v.issuer_id) as issuer_id,
             v.node_key, v.period, v.value::text as value,
             v.confidence::text as confidence,
             coalesce(v.availability_status, 'unavailable') as availability_status
      from mart.metric_node_values v
      left join mart.entity_identity ei on ei.entity_id::text = v.issuer_id
      where v.node_key = any(%s::text[])
        and {served_clause}{run_scope_clause}{issuer_scope_clause}
      order by coalesce(ei.legacy_id, v.issuer_id), v.node_key, v.period desc
    """

    alias_targets = {
        "revenue": "revenue_total",
        "price": "last_close",
    }

    cur.execute(sql, tuple(params))
    by_issuer: dict[str, dict[str, WidePanelCellDto]] = {}
    for row in cur.fetchall():
        iid = row.get("issuer_id")
        nkey = row.get("node_key")
        if not isinstance(iid, str) or not isinstance(nkey, str):
            continue
        bucket = by_issuer.setdefault(iid, {})
        targets = [nkey] if nkey in requested else []
        if (aliased := alias_targets.get(nkey)) and aliased in requested and aliased not in targets:
            targets.append(aliased)
        for target_key in targets:
            if target_key in bucket:
                continue
            bucket[target_key] = WidePanelCellDto(
                node_key=target_key,
                period=row.get("period"),
                value=row.get("value"),
                confidence=row.get("confidence"),
                availability=str(row.get("availability_status") or "unavailable"),
            )
    return by_issuer


def normalize_peg_convention(value: str | None) -> str:
    if value in {"consensus", "analyst_consensus"}:
        return "consensus"
    if value in {"guidance", "company_guidance"}:
        return "guidance"
    if value in {"geometric_cagr", "cagr_3y"}:
        return "geometric_cagr"
    return "historical_cagr"


def normalize_ranking_universe(value: str | None) -> str | None:
    clean = (value or "").strip().lower()
    if not clean:
        keys = universes_with_role("strategy")
        return keys[0] if keys else None
    if clean == "all":
        return "all"
    if clean.startswith("universe-list:"):
        clean = clean.split(":", 1)[1].strip()
    contract = load_environment_contract()
    if clean in contract.universes:
        return clean
    for key, rec in contract.universes.items():
        if clean.startswith(rec.id_prefix):
            return key
    try:
        return contract.universe_of_id(clean)
    except UnknownUniverse:
        return None


def matches_ranking_universe(universe_id: str | None, universe: str) -> bool:
    if universe == "all":
        return True
    if not universe_id:
        return False
    try:
        return load_environment_contract().universe_of_id(universe_id) == universe
    except UnknownUniverse:
        return False


def resolve_decision_availability(avail_status: Any, outcome_value: str, *, has_metrics: bool) -> str:
    status = str(avail_status or "").strip()
    if status in _PRESERVED_AVAILABILITY_STATUSES:
        return status
    if outcome_value == "excluded":
        return "excluded"
    return "available" if has_metrics else "unavailable"
