"""Allow-listed declarative wide-panel strategy evaluator (#1996)."""

from __future__ import annotations

import operator
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from truealpha_contracts.strategy import (
    DeclarativePanelStrategyDefinition,
    GoldenDecisionOutcome,
)

from factors.composite.strategy_evaluator import IssuerInput, LookAheadError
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


def _input_lookup(issuer: IssuerInput, col: str) -> tuple[Decimal, Decimal] | None:
    for candidate_key in _PANEL_KEY_TO_INPUT.get(col, (col,)):
        if candidate_key in issuer.records:
            measure, conf = issuer.records[candidate_key]
            val = measure.value if hasattr(measure, "value") else Decimal(measure)
            return val, conf
    return None


def _evaluate_panel_metric(
    issuer: IssuerInput,
    metric_key: str,
    *,
    risk_free_rate: Decimal,
) -> tuple[Decimal | None, Decimal | None]:
    issuer_class = issuer.issuer_class or IssuerClass.NON_FINANCIAL
    spec = PANEL_METRICS.get(metric_key)
    expr = spec.expr_for(issuer_class) if spec is not None else PANEL_EXPRESSIONS.get(metric_key)
    if expr is None:
        found = _input_lookup(issuer, metric_key)
        return (found[0], found[1]) if found is not None else (None, None)

    leaf_cols = leaf_consumed_columns(metric_key, issuer_class=issuer_class)
    row_inputs: dict[str, Any] = {}
    confs: list[Decimal] = []
    for col in leaf_cols:
        if col == "risk_free_rate":
            row_inputs["risk_free_rate"] = risk_free_rate
            continue
        col_spec = PANEL_METRICS.get(col)
        if col_spec is not None and col_spec.applicability and issuer_class not in col_spec.applicability:
            continue
        found = _input_lookup(issuer, col)
        if found is None:
            if col_spec is not None and col_spec.default_when_missing is not None:
                row_inputs[col] = col_spec.default_when_missing
            continue
        row_inputs[col] = found[0]
        confs.append(found[1])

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
    interim: list[tuple[IssuerInput, Decimal | None, Decimal | None, str | None]] = []

    for issuer in inputs:
        for key, knowable in issuer.knowable_at.items():
            if knowable > cutoff_at:
                raise LookAheadError(
                    f"{issuer.issuer_id}: input {key!r} has knowable_at {knowable.isoformat()} > cutoff {cutoff_at.isoformat()}"
                )
        values: dict[str, Decimal] = {}
        metric_confs: list[Decimal] = []
        exclusion: str | None = None
        for mkey in needed_metrics:
            mval, mconf = _evaluate_panel_metric(issuer, mkey, risk_free_rate=risk_free_rate)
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
    quantum = Decimal(1).scaleb(-definition.sizing.quantization.decimal_places)
    weight_each = (
        (Decimal(1) / Decimal(n_selected)).quantize(quantum, ROUND_HALF_EVEN) if n_selected > 0 else Decimal(0)
    )
    selected_ids = {item[0].issuer_id: pos for pos, item in enumerate(eligible_items[:n_selected], start=1)}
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
        if iid in selected_ids:
            decisions.append(
                DeclarativeDecision(
                    issuer_id=iid,
                    score=score,
                    confidence=overall_conf,
                    eligible=True,
                    outcome=GoldenDecisionOutcome.SELECTED,
                    rank=pos,
                    target_weight=weight_each,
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
