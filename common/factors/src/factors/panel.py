"""Standardized wide panel and native Polars pl.Expr factor evaluation (#1610)."""

from __future__ import annotations

import operator
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from typing import Any

import polars as pl
from truealpha_contracts.common import canonical_sha256
from truealpha_contracts.metrics import (
    ALL_ISSUER_CLASSES,
    PUBLISHED_COLUMNS,
    FactorVariantSpec,
    IssuerClass,
    PanelMetricSpec,
    PanelRowEvaluation,
    PeriodSemantics,
    SignPolicy,
    UnitFamily,
    UnpinnedClassError,
)
from truealpha_contracts.metrics import (
    AliasKind as AliasKind,
)
from truealpha_contracts.metrics import (
    SignFinding as SignFinding,
)
from truealpha_contracts.metrics import (
    input_key_of as input_key_of,
)
from truealpha_contracts.metrics import (
    judge_sign as judge_sign,
)
from truealpha_contracts.metrics import (
    metric_of as metric_of,
)
from truealpha_contracts.metrics import (
    node_id_for as node_id_for,
)
from truealpha_contracts.metrics import (
    tree_id_for as tree_id_for,
)
from truealpha_contracts.strategy import LaborEfficiencyTreePin, LargeModelValueV0Definition

PANEL_DECIMAL_PRECISION = 34
PANEL_DECIMAL_CONTEXT = Context(prec=PANEL_DECIMAL_PRECISION, rounding=ROUND_HALF_EVEN)

_DEC_BIN_OPS: Mapping[str, Callable[[Decimal, Decimal], Any]] = {
    "Gt": operator.gt,
    "GtEq": operator.ge,
    "Lt": operator.lt,
    "LtEq": operator.le,
    "Plus": operator.add,
    "Minus": operator.sub,
    "Multiply": operator.mul,
}
_PL_BIN_OPS: Mapping[str, Callable[[pl.Expr, pl.Expr], pl.Expr]] = {
    "Eq": operator.eq,
    "NotEq": operator.ne,
    "And": operator.and_,
    "Or": operator.or_,
    "Gt": operator.gt,
    "GtEq": operator.ge,
    "Lt": operator.lt,
    "LtEq": operator.le,
    "Plus": operator.add,
    "Minus": operator.sub,
    "Multiply": operator.mul,
    "TrueDivide": operator.truediv,
}


def _eval_bool_op(op: str, lv: Any, rv: Any) -> bool | None:
    if op == "And":
        if lv is False or rv is False:
            return False
        return None if lv is None or rv is None else bool(lv and rv)
    if lv is True or rv is True:
        return True
    return None if lv is None or rv is None else bool(lv or rv)


class _Formula:
    """Declarative dual-backend expression AST compiled once to Polars Expr or exact Decimal."""

    def to_polars(self) -> pl.Expr:
        raise NotImplementedError

    def eval_decimal(self, row: Mapping[str, Any], undef: dict[str, str], tgt: str | None = None) -> Any:
        raise NotImplementedError

    def ratio_operands(self) -> tuple[str, str] | None:
        return None

    def eq_lit(self, value: Any) -> _Bin:
        return _Bin("Eq", self, _Lit(value))

    def fill_null(self, value: _Formula | int | float | Decimal | str | None) -> _FillNull:
        return _FillNull(self, _coerce_formula(value))

    def __add__(self, other: _Formula | int | float | Decimal | str | None) -> _Bin:
        return _Bin("Plus", self, _coerce_formula(other))

    def __sub__(self, other: _Formula | int | float | Decimal | str | None) -> _Bin:
        return _Bin("Minus", self, _coerce_formula(other))

    def __mul__(self, other: _Formula | int | float | Decimal | str | None) -> _Bin:
        return _Bin("Multiply", self, _coerce_formula(other))

    def __truediv__(self, other: _Formula | int | float | Decimal | str | None) -> _Bin:
        return _Bin("TrueDivide", self, _coerce_formula(other))

    def __gt__(self, other: _Formula | int | float | Decimal | str | None) -> _Bin:
        return _Bin("Gt", self, _coerce_formula(other))

    def __ge__(self, other: _Formula | int | float | Decimal | str | None) -> _Bin:
        return _Bin("GtEq", self, _coerce_formula(other))

    def __lt__(self, other: _Formula | int | float | Decimal | str | None) -> _Bin:
        return _Bin("Lt", self, _coerce_formula(other))

    def __le__(self, other: _Formula | int | float | Decimal | str | None) -> _Bin:
        return _Bin("LtEq", self, _coerce_formula(other))

    def __and__(self, other: _Formula) -> _Bin:
        return _Bin("And", self, other)

    def __or__(self, other: _Formula) -> _Bin:
        return _Bin("Or", self, other)


@dataclass(frozen=True)
class _Col(_Formula):
    name: str

    def to_polars(self) -> pl.Expr:
        return pl.col(self.name)

    def eval_decimal(self, row: Mapping[str, Any], undef: dict[str, str], tgt: str | None = None) -> Any:
        if (val := row.get(self.name)) is None and tgt and tgt not in undef:
            undef[tgt] = undef.get(self.name, "missing_input")
        return val


@dataclass(frozen=True)
class _Lit(_Formula):
    value: int | float | Decimal | str | None

    def to_polars(self) -> pl.Expr:
        return pl.lit(self.value)

    def eval_decimal(self, row: Mapping[str, Any], undef: dict[str, str], tgt: str | None = None) -> Any:
        if self.value is None or isinstance(self.value, str):
            return self.value
        return Decimal(str(self.value))


@dataclass(frozen=True)
class _FillNull(_Formula):
    inner: _Formula
    fallback: _Formula

    def to_polars(self) -> pl.Expr:
        return self.inner.to_polars().fill_null(self.fallback.to_polars())

    def eval_decimal(self, row: Mapping[str, Any], undef: dict[str, str], tgt: str | None = None) -> Any:
        val = self.inner.eval_decimal(row, undef)
        return self.fallback.eval_decimal(row, undef) if val is None else val


@dataclass(frozen=True)
class _Bin(_Formula):
    op: str
    left: _Formula
    right: _Formula

    def to_polars(self) -> pl.Expr:
        return _PL_BIN_OPS[self.op](self.left.to_polars(), self.right.to_polars())

    def eval_decimal(self, row: Mapping[str, Any], undef: dict[str, str], tgt: str | None = None) -> Any:
        lv = self.left.eval_decimal(row, undef)
        rv = self.right.eval_decimal(row, undef)
        if self.op == "Eq":
            return lv == rv
        if self.op == "NotEq":
            return lv != rv
        if self.op in ("And", "Or"):
            return _eval_bool_op(self.op, lv, rv)
        if lv is None or rv is None:
            if tgt and tgt not in undef:
                undef[tgt] = "undefined_operand"
            return None
        ld, rd = Decimal(str(lv)), Decimal(str(rv))
        if self.op == "TrueDivide":
            if rd == 0:
                if tgt and tgt not in undef:
                    undef[tgt] = "zero_denominator"
                return None
            return ld / rd
        return _DEC_BIN_OPS[self.op](ld, rd)

    def ratio_operands(self) -> tuple[str, str] | None:
        if self.op == "TrueDivide" and isinstance(self.left, _Col) and isinstance(self.right, _Col):
            return (self.left.name, self.right.name)
        return None


@dataclass(frozen=True)
class _When(_Formula):
    pred: _Formula
    truthy: _Formula
    falsy: _Formula

    def to_polars(self) -> pl.Expr:
        return pl.when(self.pred.to_polars()).then(self.truthy.to_polars()).otherwise(self.falsy.to_polars())

    def eval_decimal(self, row: Mapping[str, Any], undef: dict[str, str], tgt: str | None = None) -> Any:
        pred = self.pred.eval_decimal(row, undef, tgt)
        if pred is None:
            if tgt and tgt not in undef:
                undef[tgt] = "undefined_operand"
            return None
        if pred:
            return self.truthy.eval_decimal(row, undef, tgt)
        val = self.falsy.eval_decimal(row, undef, tgt)
        if val is None and tgt and tgt not in undef:
            undef[tgt] = (
                "negative_operand" if isinstance(self.pred, _Bin) and self.pred.op == "GtEq" else "zero_denominator"
            )
        return val

    def ratio_operands(self) -> tuple[str, str] | None:
        return self.truthy.ratio_operands()


def _coerce_formula(value: _Formula | int | float | Decimal | str | None) -> _Formula:
    return value if isinstance(value, _Formula) else _Lit(value)


_FORMULA_BY_EXPR_ID: dict[int, _Formula] = {}
_FORMULA_BY_EXPR_STR: dict[str, _Formula] = {}


def _compile(formula: _Formula) -> pl.Expr:
    expr = formula.to_polars()
    _FORMULA_BY_EXPR_ID[id(expr)] = formula
    _FORMULA_BY_EXPR_STR[str(expr)] = formula
    return expr


def _emp_ratio_formula(numerator: str) -> _Formula:
    return _When(_Col("employees_total") > 0, _Col(numerator) / _Col("employees_total"), _Lit(None))


def _mkt_ratio_formula(denom: str) -> _Formula:
    cond = (_Col("price") > 0) & (_Col("shares_outstanding") > 0) & (_Col(denom) > 0)
    return _When(cond, (_Col("price") * _Col("shares_outstanding")) / _Col(denom), _Lit(None))


_TD_COLS = ("preferred_stock_value", "goodwill", "intangible_assets_net_excluding_goodwill")
_F_OPERATING_GROSS_PROFIT = _When(
    _Col("issuer_class").eq_lit(IssuerClass.FINANCIAL.value), _Col("pre_provision_profit"), _Col("gross_profit")
)
_F_CAPITAL_CHARGE = _Col("total_assets") * _Col("risk_free_rate")
_F_CAPITAL_ADJUSTED_GROSS_PROFIT = _Col("operating_gross_profit") - _Col("capital_charge")
_F_TANGIBLE_DEDUCTIONS = _Col(_TD_COLS[0]) + _Col(_TD_COLS[1]) + _Col(_TD_COLS[2])
_F_TANGIBLE_COMMON_EQUITY = _Col("stockholders_equity") - _Col("tangible_deductions")
_F_CHARGED_TANGIBLE_COMMON_EQUITY = _When(
    _Col("tangible_common_equity") >= 0, _Col("tangible_common_equity"), _Lit(None)
)
_F_CAPITAL_CHARGE_TCE = _Col("charged_tangible_common_equity") * _Col("risk_free_rate")
_F_CAPITAL_ADJUSTED_TCE = _Col("pre_provision_profit") - _Col("capital_charge_tce")
_F_TOTAL_GROSS_RETURN = _Col("gross_profit") + _Col("financial_returns").fill_null(0)
_F_CAPITAL_ADJUSTED_OPERATING_FINANCIAL = _When(
    _Col("issuer_class").eq_lit(IssuerClass.FINANCIAL.value),
    _Col("bank_net_revenue") - _Col("capital_charge_tce"),
    _Col("total_gross_return") - _Col("capital_charge"),
)
_F_GPPE_UNIFORM_CHARGE_V0 = _emp_ratio_formula("capital_adjusted_gross_profit")
_F_GPPE_BANKING_TCE_V1 = _emp_ratio_formula("capital_adjusted_tce")
_F_GPPE_OPERATING_FINANCIAL_V1 = _emp_ratio_formula("capital_adjusted_operating_financial")
_F_PRICE_TO_SALES = _mkt_ratio_formula("revenue")
_F_PRICE_TO_GROSS_PROFIT = _mkt_ratio_formula("gross_profit")
_F_MARKET_CAP = _When(
    (_Col("price") > 0) & (_Col("shares_outstanding") > 0), _Col("price") * _Col("shares_outstanding"), _Lit(None)
)

EXPR_OPERATING_GROSS_PROFIT: pl.Expr = _compile(_F_OPERATING_GROSS_PROFIT)
EXPR_CAPITAL_CHARGE: pl.Expr = _compile(_F_CAPITAL_CHARGE)
EXPR_CAPITAL_ADJUSTED_GROSS_PROFIT: pl.Expr = _compile(_F_CAPITAL_ADJUSTED_GROSS_PROFIT)
EXPR_TANGIBLE_DEDUCTIONS: pl.Expr = _compile(_F_TANGIBLE_DEDUCTIONS)
EXPR_TANGIBLE_COMMON_EQUITY: pl.Expr = _compile(_F_TANGIBLE_COMMON_EQUITY)
EXPR_CHARGED_TANGIBLE_COMMON_EQUITY: pl.Expr = _compile(_F_CHARGED_TANGIBLE_COMMON_EQUITY)
EXPR_CAPITAL_CHARGE_TCE: pl.Expr = _compile(_F_CAPITAL_CHARGE_TCE)
EXPR_CAPITAL_ADJUSTED_TCE: pl.Expr = _compile(_F_CAPITAL_ADJUSTED_TCE)
EXPR_TOTAL_GROSS_RETURN: pl.Expr = _compile(_F_TOTAL_GROSS_RETURN)
EXPR_CAPITAL_ADJUSTED_OPERATING_FINANCIAL: pl.Expr = _compile(_F_CAPITAL_ADJUSTED_OPERATING_FINANCIAL)
EXPR_GPPE_UNIFORM_CHARGE_V0: pl.Expr = _compile(_F_GPPE_UNIFORM_CHARGE_V0)
EXPR_GPPE_BANKING_TCE_V1: pl.Expr = _compile(_F_GPPE_BANKING_TCE_V1)
EXPR_GPPE_OPERATING_FINANCIAL_V1: pl.Expr = _compile(_F_GPPE_OPERATING_FINANCIAL_V1)
EXPR_PRICE_TO_SALES: pl.Expr = _compile(_F_PRICE_TO_SALES)
EXPR_PRICE_TO_GROSS_PROFIT: pl.Expr = _compile(_F_PRICE_TO_GROSS_PROFIT)
EXPR_MARKET_CAP: pl.Expr = _compile(_F_MARKET_CAP)

INTERMEDIATE_EXPRESSIONS: Mapping[str, pl.Expr] = {
    "operating_gross_profit": EXPR_OPERATING_GROSS_PROFIT,
    "capital_charge": EXPR_CAPITAL_CHARGE,
    "capital_adjusted_gross_profit": EXPR_CAPITAL_ADJUSTED_GROSS_PROFIT,
    "tangible_deductions": EXPR_TANGIBLE_DEDUCTIONS,
    "tangible_common_equity": EXPR_TANGIBLE_COMMON_EQUITY,
    "charged_tangible_common_equity": EXPR_CHARGED_TANGIBLE_COMMON_EQUITY,
    "capital_charge_tce": EXPR_CAPITAL_CHARGE_TCE,
    "capital_adjusted_tce": EXPR_CAPITAL_ADJUSTED_TCE,
    "total_gross_return": EXPR_TOTAL_GROSS_RETURN,
    "capital_adjusted_operating_financial": EXPR_CAPITAL_ADJUSTED_OPERATING_FINANCIAL,
}
FACTOR_EXPRESSIONS: Mapping[str, pl.Expr] = {
    "gppe_uniform_charge_v0": EXPR_GPPE_UNIFORM_CHARGE_V0,
    "gppe_banking_tce_v1": EXPR_GPPE_BANKING_TCE_V1,
    "gppe_operating_financial_v1": EXPR_GPPE_OPERATING_FINANCIAL_V1,
    "price_to_sales": EXPR_PRICE_TO_SALES,
    "price_to_gross_profit": EXPR_PRICE_TO_GROSS_PROFIT,
}
PANEL_EXPRESSIONS: Mapping[str, pl.Expr] = {**INTERMEDIATE_EXPRESSIONS, **FACTOR_EXPRESSIONS}
PANEL_INDEX_COLUMNS: frozenset[str] = frozenset({"issuer_id", "period", "issuer_class"})

_EVERY_CLASS = ALL_ISSUER_CLASSES
_NON_BANK = frozenset({IssuerClass.NON_FINANCIAL, IssuerClass.INSURANCE})
_FINANCIAL = frozenset({IssuerClass.FINANCIAL})
_CCY, _CNT, _RAT, _PER = UnitFamily.CURRENCY, UnitFamily.COUNT, UnitFamily.RATIO, UnitFamily.PER_EMPLOYEE
_FLOW, _STOCK, _DEF = (
    PeriodSemantics.FISCAL_YEAR_FLOW,
    PeriodSemantics.FISCAL_YEAR_END_STOCK,
    PeriodSemantics.DEFINITIONAL,
)
_NON_NEG, _MAY_NEG, _SIGNAL = SignPolicy.MUST_BE_NON_NEGATIVE, SignPolicy.MAY_BE_NEGATIVE, SignPolicy.SIGN_IS_SIGNAL


def _by_class(fin: _Formula, other: _Formula) -> Mapping[IssuerClass, pl.Expr]:
    fin_expr = _compile(fin)
    other_expr = _compile(other)
    return {IssuerClass.NON_FINANCIAL: other_expr, IssuerClass.INSURANCE: other_expr, IssuerClass.FINANCIAL: fin_expr}


def _s(
    k: str, u: UnitFamily | None, p: PeriodSemantics, c: frozenset[IssuerClass], s: SignPolicy | None = None, **kw: Any
) -> PanelMetricSpec:
    pol = dict.fromkeys(c, s) if s is not None else {}
    if "expr" not in kw and "definition_parameter" not in kw and u is not None:
        kw = {"metric": k, "input_key": k, "snapshot_field": k, **kw}
    return PanelMetricSpec(k, u, p, c, pol, **kw)


_E_OGP, _E_CAGP, _E_CAOF = (
    EXPR_OPERATING_GROSS_PROFIT,
    EXPR_CAPITAL_ADJUSTED_GROSS_PROFIT,
    EXPR_CAPITAL_ADJUSTED_OPERATING_FINANCIAL,
)
_OGP_MAP = _by_class(_Col("pre_provision_profit"), _Col("gross_profit"))
_CAOF_MAP = _by_class(
    _Col("bank_net_revenue") - _Col("capital_charge_tce"),
    _Col("total_gross_return") - _Col("capital_charge"),
)
CANONICAL_METRICS: tuple[PanelMetricSpec, ...] = (
    _s("labor_efficiency", None, PeriodSemantics.NONE, _EVERY_CLASS),
    _s("gross_profit", _CCY, _FLOW, _NON_BANK, _MAY_NEG),
    _s("pre_provision_profit", _CCY, _FLOW, _FINANCIAL, _MAY_NEG),
    _s("total_assets", _CCY, _STOCK, _EVERY_CLASS, _NON_NEG),
    _s("employees_total", _CNT, _STOCK, _EVERY_CLASS, _NON_NEG, input_key="headcount", snapshot_field="headcount"),
    _s("risk_free_rate", _RAT, _DEF, _EVERY_CLASS, _NON_NEG, definition_parameter="risk_free_rate"),
    _s("operating_gross_profit", _CCY, _FLOW, _EVERY_CLASS, _MAY_NEG, expr=_E_OGP, expr_by_class=_OGP_MAP),
    _s("capital_charge", _CCY, _FLOW, _EVERY_CLASS, _NON_NEG, expr=EXPR_CAPITAL_CHARGE),
    _s(
        "capital_adjusted_gross_profit",
        _CCY,
        _FLOW,
        _EVERY_CLASS,
        _SIGNAL,
        expr=_E_CAGP,
        snapshot_field="capital_adjusted_gross_profit",
    ),
    _s("gppe_uniform_charge_v0", _PER, _FLOW, _EVERY_CLASS, _SIGNAL, expr=EXPR_GPPE_UNIFORM_CHARGE_V0),
    _s("stockholders_equity", _CCY, _STOCK, _FINANCIAL, _MAY_NEG),
    _s("preferred_stock_value", _CCY, _STOCK, _FINANCIAL, _NON_NEG, default_when_missing=Decimal("0")),
    _s("goodwill", _CCY, _STOCK, _FINANCIAL, _NON_NEG),
    _s("intangible_assets_net_excluding_goodwill", _CCY, _STOCK, _FINANCIAL, _NON_NEG),
    _s("tangible_deductions", _CCY, _STOCK, _FINANCIAL, _NON_NEG, expr=EXPR_TANGIBLE_DEDUCTIONS),
    _s("tangible_common_equity", _CCY, _STOCK, _FINANCIAL, _MAY_NEG, expr=EXPR_TANGIBLE_COMMON_EQUITY),
    _s("charged_tangible_common_equity", _CCY, _STOCK, _FINANCIAL, _NON_NEG, expr=EXPR_CHARGED_TANGIBLE_COMMON_EQUITY),
    _s("capital_charge_tce", _CCY, _FLOW, _FINANCIAL, _MAY_NEG, expr=EXPR_CAPITAL_CHARGE_TCE),
    _s("capital_adjusted_tce", _CCY, _FLOW, _FINANCIAL, _SIGNAL, expr=EXPR_CAPITAL_ADJUSTED_TCE),
    _s("gppe_banking_tce_v1", _PER, _FLOW, _FINANCIAL, _SIGNAL, expr=EXPR_GPPE_BANKING_TCE_V1),
    _s("financial_assets", _CCY, _STOCK, _EVERY_CLASS, _NON_NEG),
    _s("financial_returns", _CCY, _FLOW, _NON_BANK, _MAY_NEG, default_when_missing=Decimal("0")),
    _s("bank_net_revenue", _CCY, _FLOW, _FINANCIAL, _MAY_NEG),
    _s("total_gross_return", _CCY, _FLOW, _NON_BANK, _MAY_NEG, expr=EXPR_TOTAL_GROSS_RETURN),
    _s(
        "capital_adjusted_operating_financial",
        _CCY,
        _FLOW,
        _EVERY_CLASS,
        _SIGNAL,
        expr=_E_CAOF,
        expr_by_class=_CAOF_MAP,
    ),
    _s("gppe_operating_financial_v1", _PER, _FLOW, _EVERY_CLASS, _SIGNAL, expr=EXPR_GPPE_OPERATING_FINANCIAL_V1),
    _s("revenue", _CCY, _FLOW, _EVERY_CLASS, _MAY_NEG),
    _s("net_income", _CCY, _FLOW, _EVERY_CLASS, _MAY_NEG),
    _s(
        "price",
        UnitFamily.PER_SHARE,
        PeriodSemantics.CUTOFF_INSTANT,
        _EVERY_CLASS,
        _NON_NEG,
        input_key="close",
        snapshot_field="market_price",
    ),
    _s("shares_outstanding", _CNT, PeriodSemantics.CUTOFF_INSTANT, _EVERY_CLASS, _NON_NEG),
    _s("market_cap", _CCY, PeriodSemantics.CUTOFF_INSTANT, _EVERY_CLASS, _NON_NEG, expr=EXPR_MARKET_CAP),
)
PANEL_METRICS: Mapping[str, PanelMetricSpec] = {spec.key: spec for spec in CANONICAL_METRICS}


_SHA_V0 = "9015a3713fd159cf5ba9014eb6ecbb14551da177c14bbd5d7acc17b1e2177906"
_SHA_TCE = "a6d6ca21a0a92144e46a95054b111ad4e5cd0455dcb7741991e6660e7fc8153b"
_SHA_OF = "39f0b445af54adcb0ca9c3a028c45adc353523657b336f61e387e6720f7b1a6d"
GPPE_V0_SPEC = FactorVariantSpec(
    "gppe", "production-topt-v0.2.0", "gppe_uniform_charge_v0", _EVERY_CLASS, pinned_sha256=_SHA_V0
)
GPPE_BANKING_TCE_SPEC = FactorVariantSpec(
    "gppe_banking_tce", "v2", "gppe_banking_tce_v1", _FINANCIAL, pinned_sha256=_SHA_TCE
)
GPPE_OPERATING_FINANCIAL_SPEC = FactorVariantSpec(
    "gppe_operating_financial", "1.0.0", "gppe_operating_financial_v1", _EVERY_CLASS, pinned_sha256=_SHA_OF
)
FACTOR_VARIANTS: tuple[FactorVariantSpec, ...] = (GPPE_V0_SPEC, GPPE_BANKING_TCE_SPEC, GPPE_OPERATING_FINANCIAL_SPEC)
PANEL_VARIANTS: Mapping[tuple[str, str], FactorVariantSpec] = {(v.key, v.version): v for v in FACTOR_VARIANTS}


_Specs = Mapping[str, PanelMetricSpec]
_Exprs = Mapping[str, pl.Expr]
_Variants = Mapping[tuple[str, str], FactorVariantSpec]
_Row = Mapping[str, Any]
_Pins = Mapping[str, LaborEfficiencyTreePin]


def snapshot_field_specs(metrics: _Specs = PANEL_METRICS) -> _Specs:
    return {spec.snapshot_field: spec for spec in metrics.values() if spec.is_input and spec.snapshot_field}


def consumed_columns(expr: pl.Expr) -> tuple[str, ...]:
    return tuple(name for name in expr.meta.root_names() if name not in PANEL_INDEX_COLUMNS)


def _expr_of(key: str, issuer_class: IssuerClass | None, metrics: _Specs, expressions: _Exprs) -> pl.Expr | None:
    return spec.expr_for(issuer_class) if (spec := metrics.get(key)) is not None else expressions.get(key)


def leaf_consumed_columns(
    target: str | pl.Expr,
    *,
    issuer_class: IssuerClass | None = None,
    metrics: _Specs = PANEL_METRICS,
    expressions: _Exprs = PANEL_EXPRESSIONS,
) -> tuple[str, ...]:
    seen: list[str] = []
    visiting: set[str] = set()

    def _visit(cur: str | pl.Expr) -> None:
        if isinstance(cur, str):
            if cur in PANEL_INDEX_COLUMNS:
                return
            if cur in visiting:
                raise ValueError(f"cyclic expression dependency involving {cur!r}")
            if (sub := _expr_of(cur, issuer_class, metrics, expressions)) is None:
                if cur not in seen:
                    seen.append(cur)
                return
            visiting.add(cur)
            try:
                for root in consumed_columns(sub):
                    _visit(root)
            finally:
                visiting.remove(cur)
            return
        for root in consumed_columns(cur):
            _visit(root)

    _visit(target)
    return tuple(seen)


def reachable_derived_columns(
    root: str,
    *,
    issuer_class: IssuerClass | None = None,
    metrics: _Specs = PANEL_METRICS,
    expressions: _Exprs = PANEL_EXPRESSIONS,
) -> tuple[str, ...]:
    ordered: list[str] = []
    visiting: set[str] = set()

    def _visit(key: str) -> None:
        if key in visiting:
            raise ValueError(f"cyclic expression dependency involving {key!r}")
        if key not in ordered and key not in PANEL_INDEX_COLUMNS:
            if (expr := _expr_of(key, issuer_class, metrics, expressions)) is not None:
                visiting.add(key)
                try:
                    for dep in consumed_columns(expr):
                        _visit(dep)
                finally:
                    visiting.remove(key)
                if key not in ordered:
                    ordered.append(key)

    _visit(root)
    return tuple(ordered)


def required_inputs(
    variant: FactorVariantSpec | str, issuer_class: IssuerClass, *, metrics: _Specs = PANEL_METRICS
) -> tuple[PanelMetricSpec, ...]:
    root_key = variant.root if isinstance(variant, FactorVariantSpec) else variant
    if isinstance(variant, FactorVariantSpec) and issuer_class not in variant.applicability:
        raise ValueError(f"variant {variant.key} does not apply to {issuer_class}")
    return tuple(
        metrics[n] for n in leaf_consumed_columns(root_key, issuer_class=issuer_class, metrics=metrics) if n in metrics
    )


def variant_sha256(variant: FactorVariantSpec, *, metrics: _Specs = PANEL_METRICS) -> str:
    leaves = (
        c
        for cls in variant.applicability
        for c in leaf_consumed_columns(variant.root, issuer_class=cls, metrics=metrics)
    )
    reached = sorted({variant.root, *reachable_derived_columns(variant.root, metrics=metrics), *leaves})
    if variant.pinned_sha256 is not None and all(
        metrics.get(k) == PANEL_METRICS.get(k) for k in reached if k in PANEL_METRICS
    ):
        return variant.pinned_sha256
    items = [
        dict(
            key=s.key,
            node_id=str(s.node_id),
            unit=s.unit.value if s.unit else None,
            snapshot_field=s.snapshot_field,
            input_key=s.input_key,
            expr=s.expr.meta.serialize(format="json") if s.expr is not None else None,
        )
        for k in reached
        if (s := metrics.get(k)) is not None
    ]
    return canonical_sha256({"key": variant.key, "version": variant.version, "root": variant.root, "metrics": items})


def confidence_expr(columns: Sequence[str], *, window_shifts: Sequence[int] = ()) -> pl.Expr:
    exprs = [
        e
        for col in columns
        if col not in PANEL_INDEX_COLUMNS and col != "risk_free_rate"
        for e in (pl.col(f"conf__{col}"), *(pl.col(f"conf__{col}").shift(s).over("issuer_id") for s in window_shifts))
    ]
    return pl.min_horizontal(*exprs) if exprs else pl.lit(1.0)


def build_wide_panel(rows: Sequence[Mapping[str, Any]]) -> pl.DataFrame:
    if not rows:
        return pl.DataFrame(schema={"issuer_id": pl.String, "period": pl.String, "issuer_class": pl.String})
    df = pl.DataFrame(list(rows))
    defaults = {"issuer_class": IssuerClass.NON_FINANCIAL.value, "period": "latest"}
    if missing := [pl.lit(val).alias(col) for col, val in defaults.items() if col not in df.columns]:
        df = df.with_columns(missing)
    return df.sort(["issuer_id", "period"])


def evaluate_wide_panel(
    panel: pl.DataFrame,
    *,
    targets: Sequence[str] = tuple(PANEL_EXPRESSIONS),
    expressions: _Exprs = PANEL_EXPRESSIONS,
    metrics: _Specs = PANEL_METRICS,
    include_confidence: bool = True,
) -> pl.DataFrame:
    out = panel.sort(["issuer_id", "period"]) if {"issuer_id", "period"} <= set(panel.columns) else panel
    needed: list[str] = []
    for target in targets:
        for col in reachable_derived_columns(target, metrics={}, expressions=expressions):
            if col not in needed:
                needed.append(col)
    for name in needed:
        expr = expressions[name]
        consumed = dict.fromkeys(consumed_columns(expr))
        if missing := [col for col in consumed if col not in out.columns and col not in expressions]:
            out = out.with_columns(
                [
                    pl.lit(
                        float(m.default_when_missing)
                        if (m := metrics.get(col)) is not None and m.is_input and m.default_when_missing is not None
                        else None,
                        dtype=pl.Float64,
                    ).alias(col)
                    for col in missing
                ]
            )
        if defaulted_present := [
            (col, float(m.default_when_missing))
            for col in consumed
            if col in out.columns
            and (m := metrics.get(col)) is not None
            and m.is_input
            and m.default_when_missing is not None
        ]:
            out = out.with_columns([pl.col(col).fill_null(default) for col, default in defaulted_present])
        out = out.with_columns(expr.alias(name))
        if include_confidence and (
            leaves := [c for c in leaf_consumed_columns(name, expressions=expressions) if f"conf__{c}" in out.columns]
        ):
            conf = confidence_expr(leaves)
            out = out.with_columns(pl.when(pl.col(name).is_not_null()).then(conf).otherwise(0.0).alias(f"conf__{name}"))
    return out


def _resolve_formula(expr: pl.Expr) -> _Formula:
    formula = _FORMULA_BY_EXPR_ID.get(id(expr)) or _FORMULA_BY_EXPR_STR.get(str(expr))
    if formula is None:
        raise ValueError(f"unregistered panel expression: {expr}")
    return formula


def evaluate_panel_expression_decimal(
    expr: pl.Expr,
    inputs: Mapping[str, Any],
    *,
    issuer_class: IssuerClass = IssuerClass.NON_FINANCIAL,
    metrics: _Specs = PANEL_METRICS,
    expressions: _Exprs = PANEL_EXPRESSIONS,
) -> Decimal | None:
    """Evaluate a Polars panel expression over one row in exact 34-digit Decimal precision."""
    formula = _resolve_formula(expr)
    row: dict[str, Any] = {"issuer_class": issuer_class.value, **inputs}
    undef: dict[str, str] = {}
    visiting: set[str] = set()

    def _resolve_deps(target_expr: pl.Expr) -> None:
        for col in consumed_columns(target_expr):
            if col in row:
                if (
                    row[col] is None
                    and (m := metrics.get(col)) is not None
                    and m.is_input
                    and m.default_when_missing is not None
                ):
                    row[col] = m.default_when_missing
                continue
            if col in visiting:
                raise ValueError(f"cyclic expression dependency involving {col!r}")
            if (sub := _expr_of(col, issuer_class, metrics, expressions)) is not None:
                visiting.add(col)
                try:
                    _resolve_deps(sub)
                    row[col] = _resolve_formula(sub).eval_decimal(row, undef, col)
                finally:
                    visiting.remove(col)
            elif (m := metrics.get(col)) is not None and m.is_input and m.default_when_missing is not None:
                row[col] = m.default_when_missing

    with localcontext(PANEL_DECIMAL_CONTEXT):
        _resolve_deps(expr)
        val = formula.eval_decimal(row, undef)
    return Decimal(str(val)) if isinstance(val, (Decimal, int, float)) and not isinstance(val, bool) else None


def evaluate_panel_variant(
    variant: FactorVariantSpec,
    *,
    issuer_class: IssuerClass,
    inputs: Mapping[str, Decimal | None],
    metrics: _Specs = PANEL_METRICS,
) -> PanelRowEvaluation:
    if issuer_class not in variant.applicability:
        raise ValueError(f"variant {variant.key} does not apply to {issuer_class}")
    values: dict[str, Decimal | None] = {}
    undefined: dict[str, str] = {}
    row: dict[str, Any] = {"issuer_class": issuer_class.value}
    for spec in required_inputs(variant, issuer_class, metrics=metrics):
        val = inputs.get(spec.key)
        if val is None:
            val = spec.default_when_missing
        values[spec.key] = row[spec.key] = val
        if val is None:
            undefined[spec.key] = "missing_input"
    with localcontext(PANEL_DECIMAL_CONTEXT):
        for col_key in reachable_derived_columns(variant.root, issuer_class=issuer_class, metrics=metrics):
            expr = metrics[col_key].expr_for(issuer_class)
            if expr is None:
                continue
            if any(values.get(dep) is None for dep in consumed_columns(expr)):
                undefined[col_key] = "undefined_operand"
                val = None
            else:
                val = _resolve_formula(expr).eval_decimal(row, undefined, col_key)
            values[col_key] = row[col_key] = val
    return PanelRowEvaluation(variant.key, variant.version, issuer_class, values, undefined)


def published_node(table: str, column: str, *, metrics: _Specs = PANEL_METRICS) -> PanelMetricSpec:
    return metrics[PUBLISHED_COLUMNS[table][column]]


def ratio_operands_of(spec: PanelMetricSpec, issuer_class: IssuerClass | None = None) -> tuple[str, str] | None:
    expr = spec.expr_for(issuer_class)
    if expr is None:
        return None
    return _resolve_formula(expr).ratio_operands()


def definition_pins(definition: LargeModelValueV0Definition) -> _Pins:
    if definition.labor_efficiency_tree_keys is None:
        raise ValueError(
            f"definition {definition.definition_version} pins no labor-efficiency tree; it states a formula"
        )
    return definition.labor_efficiency_tree_keys


def bound_variant(
    d: LargeModelValueV0Definition,
    cls: IssuerClass,
    *,
    variants: _Variants = PANEL_VARIANTS,
    metrics: _Specs = PANEL_METRICS,
    pins: _Pins | None = None,
) -> FactorVariantSpec:
    ver, pin = d.definition_version, (definition_pins(d) if pins is None else pins).get(cls.value)
    if pin is None:
        raise UnpinnedClassError(f"definition {ver} pins no tree for the class {cls.value}")
    if (variant := variants.get((pin.tree_key, pin.tree_version))) is None:
        raise ValueError(f"definition {ver} pins {pin.tree_key} {pin.tree_version}; panel does not register it")
    if (registered := variant_sha256(variant, metrics=metrics)) != pin.tree_sha256:
        raise ValueError(
            f"{ver} pins {pin.tree_key} {pin.tree_version} ({pin.tree_sha256}); registered tree has hash {registered}"
        )
    if cls not in variant.applicability:
        raise ValueError(f"tree {variant.key} {variant.version} does not apply to {cls.value}")
    return variant


def capital_adjusted_node(v: FactorVariantSpec, cls: IssuerClass, *, metrics: _Specs = PANEL_METRICS) -> str:
    if (pair := ratio_operands_of(metrics[v.root], cls)) is None:
        raise ValueError(f"root {v.root} of {v.key} is not a ratio expression")
    return pair[0]


def operating_numerator_node(
    v: FactorVariantSpec, cls: IssuerClass, *, metrics: _Specs = PANEL_METRICS
) -> PanelMetricSpec:
    num_key = capital_adjusted_node(v, cls, metrics=metrics)
    expr = metrics[num_key].expr_for(cls)
    if expr is None:
        raise ValueError(f"metric {num_key!r} has no expression for issuer class {cls.value!r}")
    first = consumed_columns(expr)[0]
    req = [
        m
        for k in leaf_consumed_columns(first, issuer_class=cls, metrics=metrics)
        if (m := metrics.get(k)) and m.is_input and m.default_when_missing is None
    ]
    if len(req) != 1:
        raise ValueError(f"variant {v.key}: numerator {first} does not reduce to one captured input")
    return req[0]


def uniform_tree_pins(
    variants: _Variants = PANEL_VARIANTS, metrics: _Specs = PANEL_METRICS
) -> dict[str, LaborEfficiencyTreePin]:
    v = variants[(GPPE_V0_SPEC.key, GPPE_V0_SPEC.version)]
    pin = LaborEfficiencyTreePin(tree_key=v.key, tree_version=v.version, tree_sha256=variant_sha256(v, metrics=metrics))
    return {issuer_class.value: pin for issuer_class in IssuerClass}
