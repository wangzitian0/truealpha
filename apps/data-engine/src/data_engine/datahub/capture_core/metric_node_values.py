"""Materialize evaluated Polars wide-panel metric node values into `mart.metric_node_values` (#1413, #1610)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import date
from decimal import Decimal
from typing import Any

import polars as pl
from factors.panel import (
    ALL_ISSUER_CLASSES,
    FACTOR_VARIANTS,
    PANEL_EXPRESSIONS,
    PANEL_METRICS,
    AliasKind,
    FactorVariantSpec,
    IssuerClass,
    PanelMetricSpec,
    PeriodSemantics,
    SignPolicy,
    UnitFamily,
    evaluate_panel_expression_decimal,
    evaluate_panel_variant,
    leaf_consumed_columns,
    node_id_for,
    reachable_derived_columns,
    required_inputs,
    tree_id_for,
    variant_sha256,
)
from factors.snapshot_inputs import (
    CoreSnapshotInput,
    GppeV0Definition,
    MetricAvailability,
    MetricFreshness,
    MetricInput,
)
from psycopg import Connection
from truealpha_contracts.common import canonical_sha256
from truealpha_contracts.execution import InputEvidenceStatus

from data_engine.datahub._helpers import parse_decimal
from data_engine.datahub.capture_core.status_dimensions import (
    availability_status_for,
    contract_not_applicable_issuer_ids,
)

_INSERT_NODE_VALUE_SQL = """
    insert into mart.metric_node_values (
        run_id, issuer_id, node_id, node_key, period, period_tag,
        value, unit, availability_status, reason_codes,
        source_evidence_status,
        confidence, tree_id, tree_version, tree_sha256,
        input_observation_ids
    ) values (
        %s, %s, %s, %s, %s, %s,
        %s, %s, %s, %s,
        %s,
        %s, %s, %s, %s,
        %s
    )
    on conflict (run_id, issuer_id, node_id, period) do nothing
    returning node_id
"""


def _snapshot_freshness(factor_input: CoreSnapshotInput) -> MetricFreshness:
    if any(cell.freshness is MetricFreshness.STALE for cell in factor_input.cell_inputs):
        return MetricFreshness.STALE
    if any(cell.freshness is MetricFreshness.UNKNOWN for cell in factor_input.cell_inputs):
        return MetricFreshness.UNKNOWN
    return MetricFreshness.FRESH


def _combine_freshness(
    freshnesses: Sequence[MetricFreshness | None],
    *,
    fallback: MetricFreshness,
) -> MetricFreshness:
    observed = [item for item in freshnesses if item is not None]
    if not observed:
        return fallback
    if any(item is MetricFreshness.STALE for item in observed):
        return MetricFreshness.STALE
    if any(item is MetricFreshness.UNKNOWN for item in observed):
        return MetricFreshness.UNKNOWN
    return MetricFreshness.FRESH


def _freshness_reason_codes(freshness: MetricFreshness) -> list[str]:
    if freshness is MetricFreshness.STALE:
        return ["stale_input"]
    if freshness is MetricFreshness.UNKNOWN:
        return ["unknown_freshness"]
    return []


def _spec_for_column(
    col: str,
    metrics: Mapping[str, PanelMetricSpec],
    expressions: Mapping[str, pl.Expr] = PANEL_EXPRESSIONS,
) -> PanelMetricSpec:
    if col in metrics:
        return metrics[col]
    is_derived = col in expressions
    return PanelMetricSpec(
        key=col,
        unit=UnitFamily.RATIO,
        period=PeriodSemantics.FISCAL_YEAR_FLOW,
        applicability=ALL_ISSUER_CLASSES,
        sign_policy=dict.fromkeys(ALL_ISSUER_CLASSES, SignPolicy.SIGN_IS_SIGNAL),
        expr=expressions.get(col),
        metric=col if not is_derived else None,
        input_key=col if not is_derived else None,
        snapshot_field=col if not is_derived else None,
    )


def _resolve_from_payload(
    spec: PanelMetricSpec,
    financial_payload: Mapping[str, Any],
) -> tuple[Decimal | None, str | None, Decimal | None] | None:
    for candidate_key in (spec.alias(AliasKind.METRIC), spec.alias(AliasKind.INPUT_KEY), spec.key):
        if candidate_key and candidate_key in financial_payload:
            parsed = parse_decimal(financial_payload[candidate_key])
            if parsed is not None:
                if spec.key == "employees_total" and parsed <= 0:
                    return None, "nonpositive_headcount", None
                return parsed, None, None
    return None


def _market_component_metric(
    spec: PanelMetricSpec,
    factor_input: CoreSnapshotInput,
) -> MetricInput | None:
    components = getattr(factor_input, "market_value_components", None)
    if spec.key not in ("price", "market_price", "shares_outstanding") or not components:
        return None
    comp = next(
        (c for c in components if c.listing_id == factor_input.listing_id),
        components[0],
    )
    return comp.market_price if spec.key in ("price", "market_price") else comp.shares_outstanding


def _resolve_market_component(
    spec: PanelMetricSpec,
    factor_input: CoreSnapshotInput,
) -> tuple[Decimal | None, str | None, Decimal | None] | None:
    comp_metric = _market_component_metric(spec, factor_input)
    if (
        comp_metric is not None
        and comp_metric.availability is MetricAvailability.AVAILABLE
        and comp_metric.value is not None
    ):
        return comp_metric.value, None, comp_metric.confidence
    return None


def _metric_freshness_for_spec(
    spec: PanelMetricSpec,
    factor_input: CoreSnapshotInput,
) -> MetricFreshness | None:
    if spec.alias(AliasKind.DEFINITION_PARAMETER) is not None:
        return MetricFreshness.FRESH
    field_name = spec.alias(AliasKind.CORE_SNAPSHOT_FIELD) or spec.key
    metric: Any = None
    if callable(getattr(factor_input, "metric_input", None)):
        metric = factor_input.metric_input(field_name) or factor_input.metric_input(spec.key)
    if metric is not None and isinstance(getattr(metric, "freshness", None), MetricFreshness):
        return metric.freshness
    comp_metric = _market_component_metric(spec, factor_input)
    if comp_metric is not None and isinstance(getattr(comp_metric, "freshness", None), MetricFreshness):
        return comp_metric.freshness
    if spec.default_when_missing is not None:
        return MetricFreshness.FRESH
    return None


def _resolve_snapshot_metric(
    spec: PanelMetricSpec,
    factor_input: CoreSnapshotInput,
) -> tuple[Decimal | None, str | None, Decimal | None] | None:
    field_name = spec.alias(AliasKind.CORE_SNAPSHOT_FIELD) or spec.key
    metric = factor_input.metric_input(field_name) or factor_input.metric_input(spec.key)
    if metric is not None and metric.availability is MetricAvailability.AVAILABLE and metric.value is not None:
        if field_name in ("headcount", "employees_total") and metric.value <= 0:
            return None, "nonpositive_headcount", None
        return metric.value, None, metric.confidence
    if metric is not None and metric.unavailable_reason is not None:
        # The snapshot withheld the input and named why (for example `stale_period`). The raw payload
        # still holds the value; reading it would serve what the snapshot refused (#1828).
        return None, metric.unavailable_reason.value, None
    return _resolve_market_component(spec, factor_input)


def _resolve_input_value(
    spec: PanelMetricSpec,
    *,
    factor_input: CoreSnapshotInput,
    gppe_definition: GppeV0Definition,
    financial_payload: Mapping[str, Any],
) -> tuple[Decimal | None, str | None, Decimal | None]:
    parameter = spec.alias(AliasKind.DEFINITION_PARAMETER)
    if parameter is not None:
        val = getattr(gppe_definition, parameter, None)
        return (parse_decimal(val), None if val is not None else f"missing_{parameter}", None)

    from_snapshot = _resolve_snapshot_metric(spec, factor_input)
    if from_snapshot is not None:
        return from_snapshot

    field_name = spec.alias(AliasKind.CORE_SNAPSHOT_FIELD) or spec.key
    if hasattr(factor_input, field_name) and not financial_payload.get(field_name):
        if spec.default_when_missing is not None:
            return spec.default_when_missing, None, None
        return None, f"missing_{field_name}", None

    from_payload = _resolve_from_payload(spec, financial_payload)
    if from_payload is not None:
        return from_payload
    if spec.default_when_missing is not None:
        return spec.default_when_missing, None, None
    missing_label = field_name or spec.alias(AliasKind.INPUT_KEY) or spec.alias(AliasKind.METRIC) or spec.key
    return None, f"missing_{missing_label}", None


def _node_period(
    spec: PanelMetricSpec,
    *,
    factor_input: CoreSnapshotInput,
    periods: tuple[date | None, date | None, date | None],
    financial_payload: Mapping[str, Any],
) -> tuple[str, str | None]:
    cutoff_iso = factor_input.cutoff.date().isoformat()
    if spec.period is PeriodSemantics.DEFINITIONAL:
        return "definitional", "definitional"
    if spec.period is PeriodSemantics.CUTOFF_INSTANT:
        return cutoff_iso, "cutoff"
    operating_end, revenue_end, _shares_end = periods
    tce_end_raw = financial_payload.get("tangible_equity_period_end")
    if isinstance(tce_end_raw, str) and tce_end_raw and "tce" in spec.key:
        return tce_end_raw, "FY"
    period_date = operating_end or revenue_end
    if period_date is None:
        return cutoff_iso, "cutoff"
    return period_date.isoformat(), "FY"


def load_financial_payloads_by_listing(
    connection: Connection[Any],
    observation_ids: Sequence[str],
) -> dict[str, list[dict[str, Any]]]:
    """Load `financial-fact` normalized payloads grouped by listing subject."""
    if not observation_ids:
        return {}
    rows = connection.execute(
        """
        select coalesce(p.normalized_payload->>'listing_id', o.subject_id), p.normalized_payload
        from staging.capture_normalized_observations o
        join staging.capture_observation_payloads p using (observation_id)
        where o.observation_id = any(%s) and o.semantic_type = 'financial-fact'
        """,
        (list(observation_ids),),
    ).fetchall()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for subject_id, payload in rows:
        if isinstance(payload, dict):
            grouped.setdefault(str(subject_id), []).append(payload)
    return grouped


def _snapshot_leaf_confidence(factor_input: CoreSnapshotInput) -> Decimal:
    leaf_confs = [
        m.confidence
        for m in (
            factor_input.gross_profit,
            factor_input.total_assets,
            factor_input.headcount,
            factor_input.revenue,
            factor_input.pre_provision_profit,
            *factor_input.inputs.values(),
        )
        if m is not None and m.availability is MetricAvailability.AVAILABLE and m.value is not None
    ]
    return (
        min(leaf_confs)
        if leaf_confs
        else min((cell.confidence for cell in factor_input.cell_inputs), default=Decimal("0"))
    )


def _insert_metric_node_value(
    connection: Connection[Any],
    *,
    run_id: str,
    issuer_id: str,
    node_id: Any,
    node_key: str,
    period: str,
    period_tag: str | None,
    value: Decimal | None,
    unit: str | None,
    availability: str,
    freshness: MetricFreshness,
    confidence: Decimal,
    reason_codes: list[str],
    source_evidence: InputEvidenceStatus,
    tree_id: Any,
    tree_version: str,
    tree_sha256: str,
    observation_ids: Sequence[str],
    not_applicable: bool = False,
) -> int:
    avail_status = availability_status_for(
        availability=availability,
        freshness=freshness.value,
        confidence=confidence,
        reason_codes=reason_codes,
        not_applicable=not_applicable,
    )
    row = connection.execute(
        _INSERT_NODE_VALUE_SQL,
        (
            run_id,
            issuer_id,
            node_id,
            node_key,
            period,
            period_tag,
            value,
            unit,
            avail_status.value,
            reason_codes,
            source_evidence.value,
            confidence,
            tree_id,
            tree_version,
            tree_sha256,
            list(observation_ids),
        ),
    ).fetchone()
    return 1 if row is not None else 0


_LEAF_NODE_KEYS: tuple[str, ...] = (
    "revenue",
    "gross_profit",
    "total_assets",
    "employees_total",
    "net_income",
    "price",
    "shares_outstanding",
    "pre_provision_profit",
    "stockholders_equity",
    "preferred_stock_value",
    "goodwill",
    "intangible_assets_net_excluding_goodwill",
    "bank_net_revenue",
)


def _materialize_panel_leaves(
    connection: Connection[Any],
    *,
    metrics: Mapping[str, PanelMetricSpec],
    factor_input: CoreSnapshotInput,
    issuer_class: IssuerClass,
    gppe_definition: GppeV0Definition,
    financial_payload: Mapping[str, Any],
    periods: tuple[date | None, date | None, date | None],
    freshness: MetricFreshness,
    base_confidence: Decimal,
    source_evidence: InputEvidenceStatus,
    not_applicable: bool = False,
) -> int:
    """Materialize wide-panel leaf nodes and derived market_cap alongside composite variant trees."""
    leaf_tree_id = tree_id_for("panel_leaves", "v1")
    leaf_tree_sha = canonical_sha256({"tree": "panel_leaves", "version": "v1"})
    inserted = 0
    resolved_leaves: dict[str, tuple[Decimal | None, Decimal]] = {}
    leaf_freshnesses: dict[str, MetricFreshness] = {}
    for key in _LEAF_NODE_KEYS:
        spec = metrics.get(key)
        if spec is None or issuer_class not in spec.applicability:
            continue
        val, reason, conf = _resolve_input_value(
            spec,
            factor_input=factor_input,
            gppe_definition=gppe_definition,
            financial_payload=financial_payload,
        )
        effective_conf = conf if conf is not None else base_confidence
        leaf_freshness = _metric_freshness_for_spec(spec, factor_input) or freshness
        resolved_leaves[key] = (val, effective_conf)
        leaf_freshnesses[key] = leaf_freshness
        period_str, period_tag = _node_period(
            spec, factor_input=factor_input, periods=periods, financial_payload=financial_payload
        )
        reasons = list(
            dict.fromkeys(([reason] if reason is not None else []) + _freshness_reason_codes(leaf_freshness))
        )
        avail = "available" if val is not None and reason is None else "unavailable"
        inserted += _insert_metric_node_value(
            connection,
            run_id=factor_input.run_id,
            issuer_id=factor_input.issuer_id,
            node_id=spec.node_id,
            node_key=spec.key,
            period=period_str,
            period_tag=period_tag,
            value=val if avail == "available" and leaf_freshness is MetricFreshness.FRESH else None,
            unit=spec.unit.value if spec.unit is not None else None,
            availability=avail,
            freshness=leaf_freshness,
            confidence=effective_conf
            if avail == "available" and leaf_freshness is MetricFreshness.FRESH
            else Decimal("0"),
            reason_codes=reasons,
            source_evidence=source_evidence,
            tree_id=leaf_tree_id,
            tree_version="v1",
            tree_sha256=leaf_tree_sha,
            observation_ids=factor_input.observation_ids,
            not_applicable=not_applicable,
        )
    mkt_spec = metrics.get("market_cap")
    if mkt_spec is not None and issuer_class in mkt_spec.applicability:
        price_val, price_conf = resolved_leaves.get("price", (None, Decimal("0")))
        shares_val, shares_conf = resolved_leaves.get("shares_outstanding", (None, Decimal("0")))
        mkt_freshness = _combine_freshness(
            (leaf_freshnesses.get("price"), leaf_freshnesses.get("shares_outstanding")),
            fallback=freshness,
        )
        mkt_fresh_reasons = _freshness_reason_codes(mkt_freshness)
        if (
            price_val is not None
            and shares_val is not None
            and price_val > 0
            and shares_val > 0
            and not mkt_fresh_reasons
        ):
            mkt_val: Decimal | None = price_val * shares_val
            mkt_conf = min(price_conf, shares_conf)
            mkt_avail = "available"
            mkt_reasons: list[str] = []
        else:
            mkt_val, mkt_conf, mkt_avail = None, Decimal("0"), "unavailable"
            mkt_reasons = mkt_fresh_reasons or ["no_market_cap"]
        period_str, period_tag = _node_period(
            mkt_spec, factor_input=factor_input, periods=periods, financial_payload=financial_payload
        )
        inserted += _insert_metric_node_value(
            connection,
            run_id=factor_input.run_id,
            issuer_id=factor_input.issuer_id,
            node_id=mkt_spec.node_id,
            node_key=mkt_spec.key,
            period=period_str,
            period_tag=period_tag,
            value=mkt_val,
            unit=mkt_spec.unit.value if mkt_spec.unit is not None else None,
            availability=mkt_avail,
            freshness=mkt_freshness,
            confidence=mkt_conf,
            reason_codes=mkt_reasons,
            source_evidence=source_evidence,
            tree_id=leaf_tree_id,
            tree_version="v1",
            tree_sha256=leaf_tree_sha,
            observation_ids=factor_input.observation_ids,
            not_applicable=not_applicable,
        )
    return inserted


def materialize_metric_node_values(
    connection: Connection[Any],
    *,
    factor_inputs: tuple[CoreSnapshotInput, ...],
    gppe_definition: GppeV0Definition,
    tier_definition_id: str,
    periods_by_listing: Mapping[str, tuple[date | None, date | None, date | None]],
    evidence_by_listing: Mapping[str, InputEvidenceStatus],
    variants: Sequence[FactorVariantSpec] = FACTOR_VARIANTS,
    metrics: Mapping[str, PanelMetricSpec] = PANEL_METRICS,
    extra_expressions: Mapping[str, pl.Expr] | None = None,
    not_applicable_issuers: AbstractSet[str] | None = None,
) -> int:
    """Evaluate every applicable factor variant and any extra Polars `pl.Expr` columns over the wide panel."""
    if not factor_inputs:
        return 0
    resolved_not_applicable = (
        contract_not_applicable_issuer_ids(
            connection,
            metric="gppe",
            universe_id=factor_inputs[0].universe_id,
        )
        if not_applicable_issuers is None
        else not_applicable_issuers
    )
    all_obs_ids = sorted({oid for item in factor_inputs for oid in item.observation_ids})
    financial_by_listing = {
        listing_id: payloads[-1]
        for listing_id, payloads in load_financial_payloads_by_listing(connection, all_obs_ids).items()
        if payloads
    }
    variant_hashes = {(v.key, v.version): variant_sha256(v, metrics=metrics) for v in variants}
    inserted_count = 0
    for factor_input in factor_inputs:
        issuer_class = IssuerClass(factor_input.operating_branch.value)
        freshness = _snapshot_freshness(factor_input)
        base_confidence = _snapshot_leaf_confidence(factor_input)
        financial_payload = financial_by_listing.get(factor_input.listing_id, {})
        periods = periods_by_listing.get(factor_input.listing_id, (None, None, None))
        source_evidence = evidence_by_listing.get(factor_input.listing_id, InputEvidenceStatus.DEGRADED)

        if not factor_input.primary_listing_undeclared:
            inserted_count += _materialize_panel_leaves(
                connection,
                metrics=metrics,
                factor_input=factor_input,
                issuer_class=issuer_class,
                gppe_definition=gppe_definition,
                financial_payload=financial_payload,
                periods=periods,
                freshness=freshness,
                base_confidence=base_confidence,
                source_evidence=source_evidence,
                not_applicable=factor_input.issuer_id in resolved_not_applicable,
            )
        for variant in variants:
            if issuer_class not in variant.applicability:
                continue
            inserted_count += _materialize_issuer_tree(
                connection,
                metrics=metrics,
                tree=variant,
                tree_sha256=variant_hashes[(variant.key, variant.version)],
                factor_input=factor_input,
                issuer_class=issuer_class,
                gppe_definition=gppe_definition,
                financial_payload=financial_payload,
                periods=periods,
                freshness=freshness,
                base_confidence=base_confidence,
                source_evidence=source_evidence,
                not_applicable=factor_input.issuer_id in resolved_not_applicable,
            )

    if extra_expressions:
        inserted_count += _materialize_extra_expressions(
            connection,
            factor_inputs=factor_inputs,
            gppe_definition=gppe_definition,
            periods_by_listing=periods_by_listing,
            evidence_by_listing=evidence_by_listing,
            financial_by_listing=financial_by_listing,
            metrics=metrics,
            extra_expressions=extra_expressions,
        )
    return inserted_count


def _materialize_extra_expressions(
    connection: Connection[Any],
    *,
    factor_inputs: tuple[CoreSnapshotInput, ...],
    gppe_definition: GppeV0Definition,
    periods_by_listing: Mapping[str, tuple[date | None, date | None, date | None]],
    evidence_by_listing: Mapping[str, InputEvidenceStatus],
    financial_by_listing: Mapping[str, Mapping[str, Any]],
    metrics: Mapping[str, PanelMetricSpec],
    extra_expressions: Mapping[str, pl.Expr],
) -> int:
    all_expressions = {**PANEL_EXPRESSIONS, **extra_expressions}
    consumed_leaves: set[str] = set()
    for expr in extra_expressions.values():
        consumed_leaves.update(leaf_consumed_columns(expr, metrics=metrics, expressions=all_expressions))

    count = 0
    for factor_input in factor_inputs:
        if factor_input.primary_listing_undeclared:
            continue
        issuer_class = IssuerClass(factor_input.operating_branch.value)
        freshness = _snapshot_freshness(factor_input)
        base_conf = _snapshot_leaf_confidence(factor_input)
        financial_payload = financial_by_listing.get(factor_input.listing_id, {})
        periods = periods_by_listing.get(factor_input.listing_id, (None, None, None))
        period_date = periods[0] or periods[1]
        period_str = (period_date or factor_input.cutoff.date()).isoformat()
        period_tag = "FY" if period_date is not None else "cutoff"
        input_reasons: dict[str, str] = {}
        leaf_values: dict[str, Decimal | None] = {}
        leaf_confs: dict[str, Decimal] = {}
        leaf_freshnesses: dict[str, MetricFreshness | None] = {}
        for col in sorted(consumed_leaves):
            spec = _spec_for_column(col, metrics, all_expressions)
            val, reason, conf = _resolve_input_value(
                spec,
                factor_input=factor_input,
                gppe_definition=gppe_definition,
                financial_payload=financial_payload,
            )
            leaf_values[col] = val
            leaf_confs[col] = conf if conf is not None else base_conf
            leaf_freshnesses[col] = _metric_freshness_for_spec(spec, factor_input)
            if reason is not None:
                input_reasons[col] = reason

        source_evidence = evidence_by_listing.get(factor_input.listing_id, InputEvidenceStatus.DEGRADED)
        for name, expr in extra_expressions.items():
            spec = _spec_for_column(name, metrics, all_expressions)
            leaves = leaf_consumed_columns(
                expr, issuer_class=issuer_class, metrics=metrics, expressions=all_expressions
            )
            node_freshness = _combine_freshness(
                [leaf_freshnesses.get(k) for k in leaves],
                fallback=freshness,
            )
            freshness_reasons = _freshness_reason_codes(node_freshness)
            subtree_reasons = [input_reasons[k] for k in leaves if k in input_reasons]
            node_reasons = list(dict.fromkeys([*subtree_reasons, *freshness_reasons]))
            dec_val = evaluate_panel_expression_decimal(
                expr,
                leaf_values,
                issuer_class=issuer_class,
                metrics=metrics,
                expressions=all_expressions,
            )
            if dec_val is None or subtree_reasons or freshness_reasons:
                persisted_val, avail_str, node_conf = None, "unavailable", Decimal("0")
                if not node_reasons:
                    node_reasons.append("undefined_operand")
            else:
                persisted_val = dec_val
                avail_str = "available"
                node_conf = min((leaf_confs.get(k, Decimal("0")) for k in leaves), default=base_conf)
            count += _insert_metric_node_value(
                connection,
                run_id=factor_input.run_id,
                issuer_id=factor_input.issuer_id,
                node_id=node_id_for(name),
                node_key=name,
                period=period_str,
                period_tag=period_tag,
                value=persisted_val,
                unit=spec.unit.value if spec.unit is not None else "ratio",
                availability=avail_str,
                freshness=node_freshness,
                confidence=node_conf,
                reason_codes=node_reasons,
                source_evidence=source_evidence,
                tree_id=tree_id_for(name, "v1"),
                tree_version="v1",
                tree_sha256=canonical_sha256({"key": name, "expr": expr.meta.serialize(format="json")}),
                observation_ids=factor_input.observation_ids,
            )
    return count


def _materialize_issuer_tree(
    connection: Connection[Any],
    *,
    tree: FactorVariantSpec,
    tree_sha256: str,
    factor_input: CoreSnapshotInput,
    issuer_class: IssuerClass,
    gppe_definition: GppeV0Definition,
    financial_payload: Mapping[str, Any],
    periods: tuple[date | None, date | None, date | None],
    freshness: MetricFreshness,
    base_confidence: Decimal,
    source_evidence: InputEvidenceStatus,
    metrics: Mapping[str, PanelMetricSpec] = PANEL_METRICS,
    not_applicable: bool = False,
) -> int:
    def _emit(
        node: PanelMetricSpec,
        *,
        value: Decimal | None,
        availability: str,
        node_freshness: MetricFreshness,
        confidence: Decimal,
        reason_codes: list[str],
    ) -> int:
        period_str, period_tag = _node_period(
            node, factor_input=factor_input, periods=periods, financial_payload=financial_payload
        )
        return _insert_metric_node_value(
            connection,
            run_id=factor_input.run_id,
            issuer_id=factor_input.issuer_id,
            node_id=node.node_id,
            node_key=node.key,
            period=period_str,
            period_tag=period_tag,
            value=value,
            unit=node.unit.value if node.unit is not None else None,
            availability=availability,
            freshness=node_freshness,
            confidence=confidence,
            reason_codes=reason_codes,
            source_evidence=source_evidence,
            tree_id=tree.tree_id,
            tree_version=tree.version,
            tree_sha256=tree_sha256,
            observation_ids=factor_input.observation_ids,
            not_applicable=not_applicable,
        )

    if factor_input.primary_listing_undeclared:
        return sum(
            _emit(
                metrics[node_key],
                value=None,
                availability="unavailable",
                node_freshness=freshness,
                confidence=Decimal("0"),
                reason_codes=["primary_listing_undeclared"],
            )
            for node_key in sorted(reachable_derived_columns(tree.root, issuer_class=issuer_class, metrics=metrics))
        )

    inputs: dict[str, Decimal | None] = {}
    input_reasons: dict[str, str] = {}
    input_confidences: dict[str, Decimal] = {}
    input_freshnesses: dict[str, MetricFreshness | None] = {}
    for spec in required_inputs(tree, issuer_class, metrics=metrics):
        value, reason, conf = _resolve_input_value(
            spec,
            factor_input=factor_input,
            gppe_definition=gppe_definition,
            financial_payload=financial_payload,
        )
        inputs[spec.key] = value
        input_freshnesses[spec.key] = _metric_freshness_for_spec(spec, factor_input)
        if reason is not None:
            input_reasons[spec.key] = reason
        if conf is not None:
            input_confidences[spec.key] = conf

    evaluation = evaluate_panel_variant(tree, issuer_class=issuer_class, inputs=inputs, metrics=metrics)
    count = 0
    for node_key in sorted(reachable_derived_columns(tree.root, issuer_class=issuer_class, metrics=metrics)):
        raw_val = evaluation.values.get(node_key)
        consumed_keys = leaf_consumed_columns(node_key, issuer_class=issuer_class, metrics=metrics)
        node_freshness = _combine_freshness(
            [input_freshnesses.get(k) for k in consumed_keys],
            fallback=freshness,
        )
        freshness_reasons = _freshness_reason_codes(node_freshness)
        subtree_reasons = [input_reasons[k] for k in consumed_keys if k in input_reasons]
        node_reasons = list(dict.fromkeys([*subtree_reasons, *freshness_reasons]))
        if raw_val is None and not node_reasons:
            node_reasons.append(evaluation.undefined.get(node_key, "undefined_operand"))
        if freshness_reasons or raw_val is None or subtree_reasons:
            persisted_value, availability_str, node_confidence = None, "unavailable", Decimal("0")
        else:
            persisted_value, availability_str = raw_val, "available"
            consumed_confs = [input_confidences[k] for k in consumed_keys if k in input_confidences]
            node_confidence = min(consumed_confs) if consumed_confs else base_confidence
        count += _emit(
            metrics[node_key],
            value=persisted_value,
            availability=availability_str,
            node_freshness=node_freshness,
            confidence=node_confidence,
            reason_codes=node_reasons,
        )
    return count
