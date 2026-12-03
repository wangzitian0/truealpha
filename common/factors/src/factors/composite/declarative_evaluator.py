"""Allow-listed declarative wide-panel strategy evaluator (#1996, #1742)."""

from __future__ import annotations

import operator
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from truealpha_contracts.metrics import UnitFamily
from truealpha_contracts.strategy import (
    DeclarativePanelStrategyDefinition,
    GoldenDecisionOutcome,
)

from factors.composite._evaluation_core import (
    IssuerInput,
    assert_no_lookahead,
    equal_weight_allocation,
    has_stale_period,
    has_stale_required_input,
)
from factors.measure import Measure, Money, UnitMismatchError, times
from factors.panel import (
    PANEL_EXPRESSIONS,
    PANEL_METRICS,
    IssuerClass,
    evaluate_panel_expression_decimal,
    leaf_consumed_columns,
)

_CMP_OPS: Mapping[str, Callable[[Decimal, Decimal], bool]] = {
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
}

_PANEL_KEY_TO_INPUT: Mapping[str, tuple[str, ...]] = {
    "employees_total": ("headcount", "employees_total"),
    "price": ("last_close", "price"),
}


@dataclass(frozen=True)
class DeclarativeDecision:
    issuer_id: str
    score: Decimal | None
    confidence: Decimal | None
    eligible: bool
    outcome: GoldenDecisionOutcome
    exclusion_reason: str | None = None
    rank: int | None = None
    target_weight: Decimal | None = None


def _resolve_panel_input_key(col: str, mapping: Mapping[str, Any]) -> str:
    for candidate_key in _PANEL_KEY_TO_INPUT.get(col, (col,)):
        if candidate_key in mapping:
            return candidate_key
    return col


def _input_record(issuer: IssuerInput, col: str) -> tuple[Measure, Decimal] | None:
    for candidate_key in _PANEL_KEY_TO_INPUT.get(col, (col,)):
        if candidate_key in issuer.records:
            return issuer.records[candidate_key]  # type: ignore[return-value]
    return None


def _leaf_columns_for_metric(metric_key: str, issuer_class: IssuerClass) -> tuple[str, ...]:
    spec = PANEL_METRICS.get(metric_key)
    expr = spec.expr_for(issuer_class) if spec is not None else PANEL_EXPRESSIONS.get(metric_key)
    if expr is None:
        return (metric_key,)
    cols: list[str] = []
    for col in leaf_consumed_columns(metric_key, issuer_class=issuer_class):
        if col == "risk_free_rate":
            continue
        col_spec = PANEL_METRICS.get(col)
        if col_spec is not None and col_spec.applicability and issuer_class not in col_spec.applicability:
            continue
        if col not in cols:
            cols.append(col)
    return tuple(cols)


def _positive_columns_for_metric(metric_key: str) -> frozenset[str]:
    if metric_key.startswith("gppe_"):
        return frozenset({"employees_total"})
    if metric_key == "price_to_sales":
        return frozenset({"price", "shares_outstanding", "revenue"})
    if metric_key == "price_to_gross_profit":
        return frozenset({"price", "shares_outstanding", "gross_profit"})
    return frozenset()


def _validate_units(measures_by_col: Mapping[str, Measure]) -> None:
    currencies: set[str] = set()
    for col, measure in measures_by_col.items():
        spec = PANEL_METRICS.get(col)
        if spec is not None and spec.unit is UnitFamily.CURRENCY:
            if not isinstance(measure.unit, Money):
                raise UnitMismatchError("unit_mismatch")
            currencies.add(measure.unit.currency)
    if len(currencies) > 1:
        raise UnitMismatchError("unit_mismatch")
    if "price" in measures_by_col and "shares_outstanding" in measures_by_col:
        market_cap = times(measures_by_col["price"], measures_by_col["shares_outstanding"])
        assert isinstance(market_cap.unit, Money)
        if currencies and market_cap.unit.currency not in currencies:
            raise UnitMismatchError("unit_mismatch")


def _evaluate_panel_metric(
    issuer: IssuerInput,
    metric_key: str,
    *,
    issuer_class: IssuerClass,
    risk_free_rate: Decimal,
) -> tuple[Decimal | None, Decimal | None]:
    spec = PANEL_METRICS.get(metric_key)
    expr = spec.expr_for(issuer_class) if spec is not None else PANEL_EXPRESSIONS.get(metric_key)
    if expr is None:
        found = _input_record(issuer, metric_key)
        return (found[0].value, found[1]) if found is not None else (None, None)

    leaf_cols = _leaf_columns_for_metric(metric_key, issuer_class)
    row_inputs: dict[str, Any] = {}
    confs: list[Decimal] = []
    for col in leaf_cols:
        col_spec = PANEL_METRICS.get(col)
        found = _input_record(issuer, col)
        if found is None:
            if col_spec is not None and col_spec.default_when_missing is not None:
                row_inputs[col] = col_spec.default_when_missing
            continue
        row_inputs[col] = found[0].value
        confs.append(found[1])
    if any(col == "risk_free_rate" for col in leaf_consumed_columns(metric_key, issuer_class=issuer_class)):
        row_inputs["risk_free_rate"] = risk_free_rate

    val = evaluate_panel_expression_decimal(expr, row_inputs, issuer_class=issuer_class)
    if val is None or not confs:
        return None, None
    return val, min(confs)


def evaluate_declarative_cutoff(
    inputs: Sequence[IssuerInput],
    *,
    definition: DeclarativePanelStrategyDefinition,
    cutoff_at: datetime,
    risk_free_rate: Decimal,
) -> list[DeclarativeDecision]:
    """Evaluate an allow-listed declarative strategy over wide-panel inputs at `cutoff_at`."""
    needed_metrics = tuple(dict.fromkeys([definition.rank_metric, *(f.metric for f in definition.filters)]))
    maximum_age = timedelta(days=definition.maximum_input_age_days)
    interim: list[tuple[IssuerInput, Decimal | None, Decimal | None, str | None]] = []

    for issuer in inputs:
        assert_no_lookahead(issuer, as_of=cutoff_at)
        if issuer.issuer_class is None:
            interim.append((issuer, None, None, "missing_issuer_class"))
            continue

        issuer_class = issuer.issuer_class
        required_present_cols: list[str] = []
        measures_by_col: dict[str, Measure] = {}
        exclusion: str | None = None

        for mkey in needed_metrics:
            pos_cols = _positive_columns_for_metric(mkey)
            for col in _leaf_columns_for_metric(mkey, issuer_class):
                found = _input_record(issuer, col)
                if found is None:
                    col_spec = PANEL_METRICS.get(col)
                    if col_spec is not None and col_spec.default_when_missing is not None:
                        continue
                    exclusion = f"missing:{mkey}"
                    break
                measure, _conf = found
                if col not in required_present_cols:
                    required_present_cols.append(col)
                    measures_by_col[col] = measure
                if col in pos_cols and measure.value <= 0:
                    exclusion = f"nonpositive:{col}"
                    break
            if exclusion is not None:
                break

        if exclusion is None:
            if has_stale_required_input(
                issuer,
                required_present_cols,
                as_of=cutoff_at,
                maximum_age=maximum_age,
                resolve_key=_resolve_panel_input_key,
            ):
                exclusion = "stale_required_input"
            elif has_stale_period(
                issuer,
                required_present_cols,
                as_of=cutoff_at,
                maximum_age=maximum_age,
                resolve_key=_resolve_panel_input_key,
            ):
                exclusion = "stale_period"
            else:
                try:
                    _validate_units(measures_by_col)
                except UnitMismatchError as exc:
                    exclusion = exc.reason

        values: dict[str, Decimal] = {}
        metric_confs: list[Decimal] = []
        if exclusion is None:
            for mkey in needed_metrics:
                mval, mconf = _evaluate_panel_metric(
                    issuer,
                    mkey,
                    issuer_class=issuer_class,
                    risk_free_rate=risk_free_rate,
                )
                if mval is None or mconf is None:
                    exclusion = f"missing:{mkey}"
                    break
                values[mkey] = mval
                metric_confs.append(mconf)

        overall_conf = min(metric_confs) if metric_confs else None
        if exclusion is None and definition.min_confidence is not None:
            if overall_conf is None or overall_conf < definition.min_confidence:
                exclusion = "below_confidence_floor"

        if exclusion is None:
            for rule in definition.filters:
                cmp_fn = _CMP_OPS[rule.op]
                if not cmp_fn(values[rule.metric], rule.threshold):
                    exclusion = f"filter_rejected:{rule.metric}"
                    break

        score = values.get(definition.rank_metric) if exclusion is None else None
        interim.append((issuer, score, overall_conf, exclusion))

    eligible_items = [item for item in interim if item[3] is None and item[1] is not None]
    reverse = definition.rank_direction == "desc"
    eligible_items.sort(
        key=lambda item: (-item[1] if reverse and item[1] is not None else item[1], item[0].issuer_id),
    )

    n_selected = min(len(eligible_items), definition.selection_count)
    selected_ids = [item[0].issuer_id for item in eligible_items[:n_selected]]
    weights = equal_weight_allocation(selected_ids, definition.sizing.quantization) if selected_ids else {}
    selected_ranks = {iid: pos for pos, iid in enumerate(selected_ids, start=1)}
    ranked_ids = {item[0].issuer_id: pos for pos, item in enumerate(eligible_items, start=1)}

    decisions: list[DeclarativeDecision] = []
    for issuer, score, overall_conf, exclusion in interim:
        iid = issuer.issuer_id
        if exclusion is not None:
            decisions.append(
                DeclarativeDecision(
                    issuer_id=iid,
                    score=score,
                    confidence=overall_conf,
                    eligible=False,
                    outcome=GoldenDecisionOutcome.EXCLUDED,
                    exclusion_reason=exclusion,
                )
            )
            continue
        pos = ranked_ids[iid]
        if iid in selected_ranks:
            decisions.append(
                DeclarativeDecision(
                    issuer_id=iid,
                    score=score,
                    confidence=overall_conf,
                    eligible=True,
                    outcome=GoldenDecisionOutcome.SELECTED,
                    rank=pos,
                    target_weight=weights[iid],
                )
            )
        else:
            decisions.append(
                DeclarativeDecision(
                    issuer_id=iid,
                    score=score,
                    confidence=overall_conf,
                    eligible=True,
                    outcome=GoldenDecisionOutcome.RANKED_BEYOND_SELECTION_COUNT,
                    rank=pos,
                )
            )
    return decisions
