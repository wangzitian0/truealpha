"""Canonical metric registry: unit family, period semantics, and panel specs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, Field

from truealpha_contracts.common import load_data_json

NAMESPACE_UUID: UUID = uuid5(NAMESPACE_URL, "https://github.com/wangzitian0/truealpha/metric-forest")
_REG = load_data_json("registries.v1.json")
MINTED_NODE_IDS: Mapping[str, UUID] = {k: UUID(v) for k, v in _REG["minted_nodes"]}
MINTED_TREE_IDS: Mapping[tuple[str, str], UUID] = {(k, v): UUID(uid) for (k, v), uid in _REG["minted_trees"]}


def node_id_for(key: str) -> UUID:
    return MINTED_NODE_IDS.get(key) or uuid5(NAMESPACE_UUID, f"node:{key}")


def tree_id_for(key: str, version: str) -> UUID:
    return MINTED_TREE_IDS.get((key, version)) or uuid5(NAMESPACE_UUID, f"tree:{key}:{version}")


class UnitFamily(StrEnum):
    CURRENCY = "currency"
    COUNT = "count"
    RATIO = "ratio"
    PER_SHARE = "per_share"
    PER_EMPLOYEE = "per_employee"
    PERCENTAGE = "percentage"
    TIME_YEARS = "time_years"


class MetricSpec(BaseModel):
    model_config = {"frozen": True}
    name: str = Field(min_length=1)
    unit_family: UnitFamily
    periodic: bool = False
    description: str = Field(min_length=1)


METRICS: dict[str, MetricSpec] = {
    n: MetricSpec(name=n, unit_family=UnitFamily(u), description=d, periodic=p) for n, u, d, p in _REG["metric_specs"]
}
INPUT_KEY_ALIASES: dict[str, str] = dict(_REG["input_key_aliases"])
_GPPE = MappingProxyType(
    {
        "gppe_uniform_charge_v0": "gppe_uniform_charge_v0",
        "gppe_banking_tce_v1": "gppe_banking_tce_v1",
        "capital_adjusted_gross_profit": "capital_adjusted_gross_profit",
        "capital_adjusted_tce": "capital_adjusted_tce",
    }
)
PUBLISHED_SURFACE_METRICS: Mapping[str, Mapping[str, str]] = MappingProxyType({"metric_node_values": _GPPE})
PUBLISHED_COLUMNS: Mapping[str, Mapping[str, str]] = MappingProxyType(
    {"mart.metric_node_values": _GPPE, **PUBLISHED_SURFACE_METRICS}
)


def is_registered_input_key(input_key: str) -> bool:
    return INPUT_KEY_ALIASES.get(input_key, input_key) in METRICS


def input_key_for_metric(metric: str) -> str:
    return next((k for k, name in INPUT_KEY_ALIASES.items() if name == metric), metric)


class IssuerClass(StrEnum):
    NON_FINANCIAL = "non_financial"
    FINANCIAL = "financial"
    INSURANCE = "insurance"


ALL_ISSUER_CLASSES: frozenset[IssuerClass] = frozenset(IssuerClass)


class PeriodSemantics(StrEnum):
    FISCAL_YEAR_FLOW = "fiscal-year-flow"
    FISCAL_YEAR_END_STOCK = "fiscal-year-end-stock"
    CUTOFF_INSTANT = "cutoff-instant"
    DEFINITIONAL = "definitional"
    NONE = "none"


class SignPolicy(StrEnum):
    MAY_BE_NEGATIVE = "may-be-negative"
    MUST_BE_NON_NEGATIVE = "must-be-non-negative"
    SIGN_IS_SIGNAL = "sign-is-signal"


class AliasKind(StrEnum):
    KEY = "key"
    METRIC = "metric"
    INPUT_KEY = "input_key"
    CORE_SNAPSHOT_FIELD = "snapshot_field"
    DEFINITION_PARAMETER = "definition_parameter"


@dataclass(frozen=True)
class SignFinding:
    node_key: str
    node_id: UUID
    issuer_class: IssuerClass | None
    policy: SignPolicy | None
    value: Decimal
    subject: str

    violation = property(lambda self: self.policy is None or self.policy is SignPolicy.MUST_BE_NON_NEGATIVE)
    signal = property(lambda self: self.policy is SignPolicy.SIGN_IS_SIGNAL)


@dataclass(frozen=True)
class PanelMetricSpec:
    key: str
    unit: UnitFamily | None
    period: PeriodSemantics
    applicability: frozenset[IssuerClass]
    sign_policy: Mapping[IssuerClass, SignPolicy]
    node_id: UUID = field(default_factory=lambda: UUID(int=0))
    expr: Any = None
    expr_by_class: Mapping[IssuerClass, Any] = field(default_factory=dict)
    metric: str | None = None
    input_key: str | None = None
    snapshot_field: str | None = None
    definition_parameter: str | None = None
    default_when_missing: Decimal | None = None

    def __post_init__(self) -> None:
        if self.node_id == UUID(int=0):
            object.__setattr__(self, "node_id", node_id_for(self.key))
        if self.metric is not None and self.metric not in METRICS:
            raise ValueError(f"{self.key}: unregistered metric {self.metric!r}")

    is_derived = property(lambda self: self.expr is not None or bool(self.expr_by_class))
    is_input = property(
        lambda self: not self.is_derived and self.definition_parameter is None and self.unit is not None
    )

    def expr_for(self, issuer_class: IssuerClass | None = None) -> Any:
        return self.expr_by_class[issuer_class] if issuer_class and issuer_class in self.expr_by_class else self.expr

    def alias(self, kind: AliasKind) -> str | None:
        return getattr(self, kind.value)

    def with_updates(self, **changes: Any) -> PanelMetricSpec:
        return replace(self, **changes)

    def model_copy(self, *, update: Mapping[str, Any] | None = None) -> PanelMetricSpec:
        return replace(self, **(update or {}))


@dataclass(frozen=True)
class FactorVariantSpec:
    key: str
    version: str
    root: str
    applicability: frozenset[IssuerClass]
    tree_id: UUID = field(default_factory=lambda: UUID(int=0))
    pinned_sha256: str | None = None

    def __post_init__(self) -> None:
        if self.tree_id == UUID(int=0):
            object.__setattr__(self, "tree_id", tree_id_for(self.key, self.version))


@dataclass(frozen=True)
class PanelRowEvaluation:
    variant_key: str
    variant_version: str
    issuer_class: IssuerClass
    values: Mapping[str, Decimal | None]
    undefined: Mapping[str, str] = field(default_factory=dict)


class UnpinnedClassError(ValueError):
    pass


_IC_VALS = frozenset(m.value for m in IssuerClass)


def judge_sign(spec: PanelMetricSpec, *, issuer_class: str, value: Decimal | None, subject: str) -> SignFinding | None:
    if value is None:
        return None
    dec = IssuerClass(issuer_class) if issuer_class in _IC_VALS else None
    pol = spec.sign_policy.get(dec) if dec is not None else None
    if pol is not None and (value >= 0 or pol is SignPolicy.MAY_BE_NEGATIVE):
        return None
    return SignFinding(spec.key, spec.node_id, dec, pol, value, subject)


def metric_of(spec: PanelMetricSpec) -> str:
    return spec.metric or spec.key


def input_key_of(spec: PanelMetricSpec) -> str:
    return spec.input_key or input_key_for_metric(metric_of(spec))


# ---------------------------------------------------------------------------
# Declarative 3D Factor Workbench Catalog & Forest Metadata (zero Polars)
# ---------------------------------------------------------------------------


class FactorValueKind(StrEnum):
    CURRENCY = "currency"
    PER_EMPLOYEE = "per_employee"
    PER_SHARE = "per_share"
    RATIO = "ratio"
    PERCENTAGE = "percentage"
    COUNT = "count"
    TIME_YEARS = "time_years"
    ENUM = "enum"
    TEXT = "text"


class FactorNodeKind(StrEnum):
    COMPOSITE = "composite"
    DERIVED = "derived"
    INPUT = "input"
    PARAMETER = "parameter"
    CATEGORICAL = "categorical"


@dataclass(frozen=True)
class FactorCategorySpec:
    category_id: str
    label: str
    short_label: str
    order: int
    description: str


@dataclass(frozen=True)
class FactorCatalogEntry:
    key: str
    label: str
    short_label: str
    category_id: str
    tags: tuple[str, ...]
    node_kind: FactorNodeKind
    value_kind: FactorValueKind
    default_sort: str = "desc"
    rankable: bool = True
    formula_op: str | None = None
    formula_display: str | None = None
    children: tuple[str, ...] = ()
    children_by_class: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    source_field_keys: tuple[str, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class ForestTreeTemplate:
    tree_key: str
    title: str
    subtitle: str
    category_id: str
    root_keys: tuple[str, ...]
    applicability_note: str | None = None


FACTOR_CATEGORIES: tuple[FactorCategorySpec, ...] = (
    FactorCategorySpec(
        category_id="valuation_composite",
        label="Valuation & Strategy Decisions",
        short_label="Valuation",
        order=1,
        description="Composite valuation gaps, multiples, tiers, and portfolio weights.",
    ),
    FactorCategorySpec(
        category_id="labor_efficiency",
        label="Labor Efficiency & GPPE Trees",
        short_label="GPPE / Efficiency",
        order=2,
        description="Capital-adjusted gross profit per employee across uniform, operating+financial, and banking TCE trees.",
    ),
    FactorCategorySpec(
        category_id="growth_peg",
        label="Growth & Multi-Convention PEG",
        short_label="Growth / PEG",
        order=3,
        description="PEG ratios and ranks across historical CAGR, consensus, 3Y geometric CAGR, and company guidance.",
    ),
    FactorCategorySpec(
        category_id="capital_balance_sheet",
        label="Capital Charge & Balance Sheet",
        short_label="Balance Sheet",
        order=4,
        description="Assets, equity, intangible deductions, tangible common equity, and risk-free capital charges.",
    ),
    FactorCategorySpec(
        category_id="income_scale_market",
        label="Income, Scale & Market Inputs",
        short_label="Fundamentals",
        order=5,
        description="Revenue, gross profit, net income, market capitalization, share count, price, and headcount.",
    ),
    FactorCategorySpec(
        category_id="extended_factors",
        label="Extended & Experimental Factors",
        short_label="Extended",
        order=6,
        description="Dynamically discovered metric nodes materialized in mart.metric_node_values.",
    ),
)

FACTOR_CATEGORY_BY_ID: Mapping[str, FactorCategorySpec] = {c.category_id: c for c in FACTOR_CATEGORIES}


_E = FactorCatalogEntry
_NK = FactorNodeKind
_VK = FactorValueKind

_OP_GP_BY_CLASS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        IssuerClass.NON_FINANCIAL.value: ("gross_profit",),
        IssuerClass.INSURANCE.value: ("gross_profit",),
        IssuerClass.FINANCIAL.value: ("pre_provision_profit",),
    }
)
_CAOF_BY_CLASS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        IssuerClass.NON_FINANCIAL.value: ("total_gross_return", "capital_charge"),
        IssuerClass.INSURANCE.value: ("total_gross_return", "capital_charge"),
        IssuerClass.FINANCIAL.value: ("bank_net_revenue", "capital_charge_tce"),
    }
)

_RAW_CATALOG_ENTRIES: tuple[FactorCatalogEntry, ...] = (
    # --- Valuation & Strategy Decisions ---
    _E(
        "strategy_rank",
        "Strategy Rank (Valuation Gap)",
        "Strategy Rank",
        "valuation_composite",
        ("Valuation", "Decision", "Root"),
        _NK.COMPOSITE,
        _VK.COUNT,
        "asc",
        True,
        None,
        "Selected & ranked by valuation gap",
        ("valuation_gap",),
        description="Default governed strategy ranking across eligible issuers.",
    ),
    _E(
        "valuation_gap",
        "Valuation Gap",
        "Gap",
        "valuation_composite",
        ("Valuation", "Decision", "Root"),
        _NK.COMPOSITE,
        _VK.PERCENTAGE,
        "desc",
        True,
        "÷",
        "(target_multiple − current_multiple) ÷ current_multiple",
        ("target_multiple", "current_multiple", "tier"),
        description="Upside/downside gap between assigned tier target multiple and current market multiple.",
    ),
    _E(
        "tier",
        "Valuation Tier",
        "Tier",
        "valuation_composite",
        ("Valuation", "Classification", "Categorical"),
        _NK.CATEGORICAL,
        _VK.ENUM,
        "asc",
        False,
        "tier-map",
        "Tier mapped from capital_adjusted_labor_efficiency",
        ("capital_adjusted_labor_efficiency",),
        description="Strategy valuation tier assigned from capital-adjusted labor efficiency.",
    ),
    _E(
        "outcome",
        "Decision Outcome",
        "Outcome",
        "valuation_composite",
        ("Valuation", "Classification", "Categorical"),
        _NK.CATEGORICAL,
        _VK.ENUM,
        "asc",
        False,
        "guard",
        "selected / eligible / excluded",
        (),
        description="Strategy eligibility and selection outcome.",
    ),
    _E(
        "valuation_basis",
        "Valuation Basis",
        "Basis",
        "valuation_composite",
        ("Valuation", "Metadata", "Categorical"),
        _NK.CATEGORICAL,
        _VK.TEXT,
        "asc",
        False,
        None,
        "price_to_gross_profit or price_to_sales",
        (),
        description="Multiple basis selected for this issuer's valuation gap.",
    ),
    _E(
        "current_multiple",
        "Current Multiple",
        "Curr Mult",
        "valuation_composite",
        ("Valuation", "Multiple"),
        _NK.COMPOSITE,
        _VK.RATIO,
        "asc",
        True,
        "branch",
        "Active basis multiple (P/GP or P/S)",
        ("price_to_gross_profit", "price_to_sales"),
        description="Current market multiple on the active valuation basis.",
    ),
    _E(
        "target_multiple",
        "Target Multiple",
        "Tgt Mult",
        "valuation_composite",
        ("Valuation", "Multiple"),
        _NK.COMPOSITE,
        _VK.RATIO,
        "desc",
        True,
        "tier-map",
        "Target multiple band midpoint for assigned tier",
        ("tier",),
        description="Model target multiple midpoint implied by the assigned valuation tier.",
    ),
    _E(
        "target_weight",
        "Target Portfolio Weight",
        "Weight",
        "valuation_composite",
        ("Valuation", "Portfolio"),
        _NK.COMPOSITE,
        _VK.PERCENTAGE,
        "desc",
        True,
        "branch",
        "Equal/risk-adjusted weight across selected issuers",
        ("valuation_gap", "outcome"),
        description="Assigned portfolio weight in the strategy run.",
    ),
    _E(
        "price_to_gross_profit",
        "Price / Gross Profit",
        "P/GP",
        "valuation_composite",
        ("Valuation", "Multiple", "Derived"),
        _NK.DERIVED,
        _VK.RATIO,
        "asc",
        True,
        "÷",
        "(price × shares_outstanding) ÷ gross_profit",
        ("price", "shares_outstanding", "gross_profit"),
        description="Market capitalization divided by annual gross profit.",
    ),
    _E(
        "price_to_sales",
        "Price / Sales",
        "P/S",
        "valuation_composite",
        ("Valuation", "Multiple", "Derived"),
        _NK.DERIVED,
        _VK.RATIO,
        "asc",
        True,
        "÷",
        "(price × shares_outstanding) ÷ revenue",
        ("price", "shares_outstanding", "revenue"),
        description="Market capitalization divided by annual revenue.",
    ),
    _E(
        "confidence",
        "Composite Confidence",
        "Confidence",
        "valuation_composite",
        ("Quality", "Confidence"),
        _NK.COMPOSITE,
        _VK.RATIO,
        "desc",
        True,
        "min",
        "min(input confidences)",
        (),
        description="Bounded 0-1 confidence score capped at the minimum consumed input confidence.",
    ),
    # --- Labor Efficiency & GPPE Trees ---
    _E(
        "capital_adjusted_labor_efficiency",
        "Active Labor Efficiency",
        "Labor Eff.",
        "labor_efficiency",
        ("Efficiency", "Active", "Root"),
        _NK.COMPOSITE,
        _VK.PER_EMPLOYEE,
        "desc",
        True,
        "branch",
        "Active GPPE branch selected by strategy definition",
        ("gppe_uniform_charge_v0", "gppe_banking_tce_v1"),
        description="Primary capital-adjusted labor efficiency used by the strategy decision.",
    ),
    _E(
        "gppe_uniform_charge_v0",
        "GPPE Uniform Charge (v0)",
        "GPPE Uniform",
        "labor_efficiency",
        ("Efficiency", "GPPE Uniform", "Root"),
        _NK.DERIVED,
        _VK.PER_EMPLOYEE,
        "desc",
        True,
        "÷",
        "capital_adjusted_gross_profit ÷ employees_total",
        ("employees_total", "capital_adjusted_gross_profit"),
        description="Operating gross profit minus uniform capital charge on total assets, divided by headcount.",
    ),
    _E(
        "gppe_operating_financial_v1",
        "GPPE Operating + Financial (v1)",
        "GPPE Op+Fin",
        "labor_efficiency",
        ("Efficiency", "GPPE Op+Fin", "Root"),
        _NK.DERIVED,
        _VK.PER_EMPLOYEE,
        "desc",
        True,
        "÷",
        "capital_adjusted_operating_financial ÷ employees_total",
        ("employees_total", "capital_adjusted_operating_financial"),
        description="Class-aware operating plus financial return minus capital charge, divided by headcount.",
    ),
    _E(
        "gppe_banking_tce_v1",
        "GPPE Banking TCE (v1)",
        "GPPE Banking",
        "labor_efficiency",
        ("Efficiency", "Banking TCE", "Root"),
        _NK.DERIVED,
        _VK.PER_EMPLOYEE,
        "desc",
        True,
        "÷",
        "capital_adjusted_tce ÷ employees_total",
        ("employees_total", "capital_adjusted_tce"),
        description="Banking pre-provision profit minus TCE capital charge, divided by headcount.",
    ),
    _E(
        "capital_adjusted_gross_profit",
        "Capital-Adjusted Gross Profit",
        "Cap-Adj GP",
        "labor_efficiency",
        ("Efficiency", "GPPE Uniform", "Intermediate"),
        _NK.DERIVED,
        _VK.CURRENCY,
        "desc",
        True,
        "−",
        "operating_gross_profit − capital_charge",
        ("operating_gross_profit", "capital_charge"),
        description="Operating gross profit after deducting risk-free charge on total assets.",
    ),
    _E(
        "capital_adjusted_operating_financial",
        "Cap-Adj Operating & Financial",
        "Cap-Adj Op+Fin",
        "labor_efficiency",
        ("Efficiency", "GPPE Op+Fin", "Intermediate"),
        _NK.DERIVED,
        _VK.CURRENCY,
        "desc",
        True,
        "branch",
        "if financial: bank_net_revenue − capital_charge_tce; else: total_gross_return − capital_charge",
        ("bank_net_revenue", "capital_charge_tce", "total_gross_return", "capital_charge"),
        _CAOF_BY_CLASS,
        description="Branch-aware return net of capital charge.",
    ),
    _E(
        "capital_adjusted_tce",
        "Capital-Adjusted TCE Profit",
        "Cap-Adj TCE",
        "labor_efficiency",
        ("Efficiency", "Banking TCE", "Intermediate"),
        _NK.DERIVED,
        _VK.CURRENCY,
        "desc",
        True,
        "−",
        "pre_provision_profit − capital_charge_tce",
        ("pre_provision_profit", "capital_charge_tce"),
        description="Pre-provision profit net of tangible common equity capital charge.",
    ),
    _E(
        "operating_gross_profit",
        "Operating Gross Profit",
        "Op GP",
        "labor_efficiency",
        ("Efficiency", "GPPE Uniform", "Intermediate"),
        _NK.DERIVED,
        _VK.CURRENCY,
        "desc",
        True,
        "branch",
        "if financial: pre_provision_profit; else: gross_profit",
        ("pre_provision_profit", "gross_profit"),
        _OP_GP_BY_CLASS,
        description="Branch-normalized gross profit numerator.",
    ),
    _E(
        "total_gross_return",
        "Total Gross Return",
        "Tot Gross Ret",
        "labor_efficiency",
        ("Efficiency", "GPPE Op+Fin", "Intermediate"),
        _NK.DERIVED,
        _VK.CURRENCY,
        "desc",
        True,
        "+",
        "gross_profit + financial_returns (default 0)",
        ("gross_profit", "financial_returns"),
        description="Operating gross profit plus financial returns.",
    ),
    # --- Growth & Multi-Convention PEG ---
    _E(
        "peg",
        "PEG (Historical CAGR)",
        "PEG (Hist)",
        "growth_peg",
        ("Growth", "PEG", "Root"),
        _NK.COMPOSITE,
        _VK.RATIO,
        "asc",
        True,
        "÷",
        "P/E ÷ historical_eps_cagr",
        ("net_income", "market_cap"),
        description="Price-to-earnings relative to historical earnings CAGR.",
    ),
    _E(
        "peg_consensus",
        "PEG (Analyst Consensus)",
        "PEG (Cons)",
        "growth_peg",
        ("Growth", "PEG", "Consensus"),
        _NK.DERIVED,
        _VK.RATIO,
        "asc",
        True,
        "÷",
        "P/E ÷ analyst_consensus_growth",
        (),
        description="PEG computed under analyst consensus earnings growth convention.",
    ),
    _E(
        "peg_geometric_cagr",
        "PEG (3Y Geometric CAGR)",
        "PEG (3Y Geom)",
        "growth_peg",
        ("Growth", "PEG", "Geometric"),
        _NK.DERIVED,
        _VK.RATIO,
        "asc",
        True,
        "÷",
        "P/E ÷ geometric_3y_eps_cagr",
        (),
        description="PEG computed under 3-year geometric earnings CAGR convention.",
    ),
    _E(
        "peg_guidance",
        "PEG (Company Guidance)",
        "PEG (Guide)",
        "growth_peg",
        ("Growth", "PEG", "Guidance"),
        _NK.DERIVED,
        _VK.RATIO,
        "asc",
        True,
        "÷",
        "P/E ÷ company_guidance_growth",
        (),
        description="PEG computed under company-issued earnings guidance convention.",
    ),
    _E(
        "peg_consensus_rank",
        "PEG Rank (Consensus)",
        "PEG Cons Rank",
        "growth_peg",
        ("Growth", "PEG", "Rank"),
        _NK.DERIVED,
        _VK.COUNT,
        "asc",
        True,
        None,
        "Cross-sectional rank of peg_consensus",
        ("peg_consensus",),
        description="Cross-sectional rank under analyst consensus PEG convention.",
    ),
    _E(
        "peg_geometric_cagr_rank",
        "PEG Rank (3Y Geometric)",
        "PEG 3Y Rank",
        "growth_peg",
        ("Growth", "PEG", "Rank"),
        _NK.DERIVED,
        _VK.COUNT,
        "asc",
        True,
        None,
        "Cross-sectional rank of peg_geometric_cagr",
        ("peg_geometric_cagr",),
        description="Cross-sectional rank under 3Y geometric CAGR PEG convention.",
    ),
    _E(
        "peg_guidance_rank",
        "PEG Rank (Guidance)",
        "PEG Guide Rank",
        "growth_peg",
        ("Growth", "PEG", "Rank"),
        _NK.DERIVED,
        _VK.COUNT,
        "asc",
        True,
        None,
        "Cross-sectional rank of peg_guidance",
        ("peg_guidance",),
        description="Cross-sectional rank under company guidance PEG convention.",
    ),
    # --- Capital Charge & Balance Sheet ---
    _E(
        "capital_charge",
        "Capital Charge (Total Assets)",
        "Cap Charge",
        "capital_balance_sheet",
        ("Balance Sheet", "Capital Charge", "Intermediate"),
        _NK.DERIVED,
        _VK.CURRENCY,
        "desc",
        True,
        "×",
        "total_assets × risk_free_rate",
        ("total_assets", "risk_free_rate"),
        description="Uniform opportunity-cost charge on total balance sheet assets.",
    ),
    _E(
        "capital_charge_tce",
        "Capital Charge (Banking TCE)",
        "TCE Charge",
        "capital_balance_sheet",
        ("Balance Sheet", "Banking TCE", "Intermediate"),
        _NK.DERIVED,
        _VK.CURRENCY,
        "desc",
        True,
        "×",
        "charged_tangible_common_equity × risk_free_rate",
        ("charged_tangible_common_equity", "risk_free_rate"),
        description="Opportunity-cost charge on non-negative tangible common equity.",
    ),
    _E(
        "charged_tangible_common_equity",
        "Charged TCE (≥ 0 Guard)",
        "Charged TCE",
        "capital_balance_sheet",
        ("Balance Sheet", "Banking TCE", "Intermediate"),
        _NK.DERIVED,
        _VK.CURRENCY,
        "desc",
        True,
        "guard",
        "tangible_common_equity if ≥ 0 else null",
        ("tangible_common_equity",),
        description="Non-negative guard on tangible common equity before applying capital charge.",
    ),
    _E(
        "tangible_common_equity",
        "Tangible Common Equity",
        "TCE",
        "capital_balance_sheet",
        ("Balance Sheet", "Banking TCE", "Intermediate"),
        _NK.DERIVED,
        _VK.CURRENCY,
        "desc",
        True,
        "−",
        "stockholders_equity − tangible_deductions",
        ("stockholders_equity", "tangible_deductions"),
        description="Common equity less preferred stock, goodwill, and net intangibles.",
    ),
    _E(
        "tangible_deductions",
        "Tangible Equity Deductions",
        "Tang Ded.",
        "capital_balance_sheet",
        ("Balance Sheet", "Banking TCE", "Intermediate"),
        _NK.DERIVED,
        _VK.CURRENCY,
        "desc",
        True,
        "+",
        "preferred_stock_value + goodwill + intangibles",
        ("preferred_stock_value", "goodwill", "intangible_assets_net_excluding_goodwill"),
        description="Sum of preferred equity, goodwill, and net intangible assets.",
    ),
    _E(
        "total_assets",
        "Total Assets",
        "Assets",
        "capital_balance_sheet",
        ("Balance Sheet", "Leaf Input"),
        _NK.INPUT,
        _VK.CURRENCY,
        "desc",
        True,
        None,
        None,
        (),
        source_field_keys=("total_assets",),
        description="Total balance sheet assets at fiscal period end.",
    ),
    _E(
        "stockholders_equity",
        "Stockholders Equity",
        "Equity",
        "capital_balance_sheet",
        ("Balance Sheet", "Leaf Input"),
        _NK.INPUT,
        _VK.CURRENCY,
        "desc",
        True,
        None,
        None,
        (),
        source_field_keys=("stockholders_equity",),
        description="Total stockholders equity at fiscal period end.",
    ),
    _E(
        "preferred_stock_value",
        "Preferred Stock Value",
        "Preferred",
        "capital_balance_sheet",
        ("Balance Sheet", "Leaf Input"),
        _NK.INPUT,
        _VK.CURRENCY,
        "desc",
        True,
        None,
        None,
        (),
        source_field_keys=("preferred_stock_value",),
        description="Preferred stock liquidation/carrying value (defaults to 0 when absent).",
    ),
    _E(
        "goodwill",
        "Goodwill",
        "Goodwill",
        "capital_balance_sheet",
        ("Balance Sheet", "Leaf Input"),
        _NK.INPUT,
        _VK.CURRENCY,
        "desc",
        True,
        None,
        None,
        (),
        source_field_keys=("goodwill",),
        description="Balance sheet goodwill.",
    ),
    _E(
        "intangible_assets_net_excluding_goodwill",
        "Intangibles (ex. Goodwill)",
        "Intangibles",
        "capital_balance_sheet",
        ("Balance Sheet", "Leaf Input"),
        _NK.INPUT,
        _VK.CURRENCY,
        "desc",
        True,
        None,
        None,
        (),
        source_field_keys=("intangible_assets_net_excluding_goodwill",),
        description="Net intangible assets excluding goodwill.",
    ),
    _E(
        "financial_assets",
        "Financial Assets",
        "Fin Assets",
        "capital_balance_sheet",
        ("Balance Sheet", "Leaf Input"),
        _NK.INPUT,
        _VK.CURRENCY,
        "desc",
        True,
        None,
        None,
        (),
        source_field_keys=("financial_assets",),
        description="Financial asset base used for operating/financial analysis.",
    ),
    _E(
        "risk_free_rate",
        "Risk-Free Rate",
        "Rf Rate",
        "capital_balance_sheet",
        ("Parameters", "Macro"),
        _NK.PARAMETER,
        _VK.PERCENTAGE,
        "desc",
        False,
        None,
        "Macro / definition parameter",
        (),
        description="Annualized risk-free capital charge rate.",
    ),
    # --- Income, Scale & Market Inputs ---
    _E(
        "market_cap",
        "Market Capitalization",
        "Market Cap",
        "income_scale_market",
        ("Market", "Scale", "Derived"),
        _NK.DERIVED,
        _VK.CURRENCY,
        "desc",
        True,
        "×",
        "price × shares_outstanding",
        ("price", "shares_outstanding"),
        description="Point-in-time market capitalization at strategy cutoff.",
    ),
    _E(
        "revenue",
        "Revenue",
        "Revenue",
        "income_scale_market",
        ("Income", "Scale", "Leaf Input"),
        _NK.INPUT,
        _VK.CURRENCY,
        "desc",
        True,
        None,
        None,
        (),
        source_field_keys=("revenue",),
        description="Annual consolidated revenue.",
    ),
    _E(
        "gross_profit",
        "Gross Profit",
        "Gross Profit",
        "income_scale_market",
        ("Income", "Leaf Input"),
        _NK.INPUT,
        _VK.CURRENCY,
        "desc",
        True,
        None,
        None,
        (),
        source_field_keys=("gross_profit",),
        description="Annual operating gross profit.",
    ),
    _E(
        "pre_provision_profit",
        "Pre-Provision Profit",
        "PPOP",
        "income_scale_market",
        ("Income", "Banking", "Leaf Input"),
        _NK.INPUT,
        _VK.CURRENCY,
        "desc",
        True,
        None,
        None,
        (),
        source_field_keys=("pre_provision_profit",),
        description="Banking pre-provision operating profit.",
    ),
    _E(
        "bank_net_revenue",
        "Bank Net Revenue",
        "Bank Net Rev",
        "income_scale_market",
        ("Income", "Banking", "Leaf Input"),
        _NK.INPUT,
        _VK.CURRENCY,
        "desc",
        True,
        None,
        None,
        (),
        source_field_keys=("bank_net_revenue",),
        description="Net interest income plus non-interest income for banks.",
    ),
    _E(
        "financial_returns",
        "Financial Returns",
        "Fin Returns",
        "income_scale_market",
        ("Income", "Leaf Input"),
        _NK.INPUT,
        _VK.CURRENCY,
        "desc",
        True,
        None,
        None,
        (),
        source_field_keys=("financial_returns",),
        description="Investment and financial returns for non-financial issuers (default 0).",
    ),
    _E(
        "net_income",
        "Net Income",
        "Net Income",
        "income_scale_market",
        ("Income", "Leaf Input"),
        _NK.INPUT,
        _VK.CURRENCY,
        "desc",
        True,
        None,
        None,
        (),
        source_field_keys=("net_income",),
        description="Annual consolidated net income.",
    ),
    _E(
        "employees_total",
        "Employees (Headcount)",
        "Employees",
        "income_scale_market",
        ("Scale", "Leaf Input"),
        _NK.INPUT,
        _VK.COUNT,
        "desc",
        True,
        None,
        None,
        (),
        source_field_keys=("headcount", "employees_total"),
        description="Total full-time employees reported in SEC filings.",
    ),
    _E(
        "price",
        "Market Close Price",
        "Price",
        "income_scale_market",
        ("Market", "Leaf Input"),
        _NK.INPUT,
        _VK.PER_SHARE,
        "desc",
        True,
        None,
        None,
        (),
        source_field_keys=("close", "price"),
        description="Adjusted closing price at cutoff date.",
    ),
    _E(
        "shares_outstanding",
        "Shares Outstanding",
        "Shares",
        "income_scale_market",
        ("Market", "Leaf Input"),
        _NK.INPUT,
        _VK.COUNT,
        "desc",
        True,
        None,
        None,
        (),
        source_field_keys=("shares_outstanding",),
        description="Diluted or basic shares outstanding at cutoff.",
    ),
)

FACTOR_CATALOG: Mapping[str, FactorCatalogEntry] = MappingProxyType({e.key: e for e in _RAW_CATALOG_ENTRIES})

FOREST_TREE_TEMPLATES: tuple[ForestTreeTemplate, ...] = (
    ForestTreeTemplate(
        tree_key="valuation_decision",
        title="Valuation & Tier Decision Tree",
        subtitle="How multiples, tier assignment, and gap combine into strategy rank",
        category_id="valuation_composite",
        root_keys=("valuation_gap", "tier", "target_weight"),
    ),
    ForestTreeTemplate(
        tree_key="gppe_uniform",
        title="GPPE Uniform Capital-Charge Tree (v0)",
        subtitle="Uniform total-asset capital charge divided by headcount",
        category_id="labor_efficiency",
        root_keys=("gppe_uniform_charge_v0",),
        applicability_note="Cross-sector baseline tree",
    ),
    ForestTreeTemplate(
        tree_key="gppe_operating_financial",
        title="GPPE Operating + Financial Return Tree (v1)",
        subtitle="Class-aware operating plus financial return net of capital charge",
        category_id="labor_efficiency",
        root_keys=("gppe_operating_financial_v1",),
        applicability_note="Non-financial & financial branch tree",
    ),
    ForestTreeTemplate(
        tree_key="gppe_banking_tce",
        title="Banking Tangible Common Equity Tree (v1)",
        subtitle="Pre-provision profit net of tangible common equity charge",
        category_id="labor_efficiency",
        root_keys=("gppe_banking_tce_v1",),
        applicability_note="Financial institutions only",
    ),
    ForestTreeTemplate(
        tree_key="peg_conventions",
        title="Multi-Convention Growth & PEG Tree",
        subtitle="Side-by-side comparison across historical, consensus, 3Y geometric, and guidance conventions",
        category_id="growth_peg",
        root_keys=("peg", "peg_consensus", "peg_geometric_cagr", "peg_guidance"),
    ),
    ForestTreeTemplate(
        tree_key="fundamentals_and_scale",
        title="Scale, Market & Extended Factors",
        subtitle="Market capitalization, income scale, and any dynamically materialized factors",
        category_id="income_scale_market",
        root_keys=("market_cap", "revenue", "net_income"),
    ),
)


def _infer_value_kind(key: str, unit: str | None) -> FactorValueKind:
    u = (unit or "").strip().lower()
    if u in {"usd", "currency", "money"}:
        return FactorValueKind.CURRENCY
    if u in {"usd_per_employee", "per_employee", "usd/employee"}:
        return FactorValueKind.PER_EMPLOYEE
    if u in {"per_share", "usd_per_share"}:
        return FactorValueKind.PER_SHARE
    if u in {"ratio", "multiple", "x"}:
        return FactorValueKind.RATIO
    if u in {"pct", "percent", "percentage", "%"}:
        return FactorValueKind.PERCENTAGE
    if u in {"count", "employees", "shares", "rank"}:
        return FactorValueKind.COUNT
    if u in {"years", "time_years"}:
        return FactorValueKind.TIME_YEARS
    if spec := METRICS.get(key):
        mapping = {
            UnitFamily.CURRENCY: FactorValueKind.CURRENCY,
            UnitFamily.PER_EMPLOYEE: FactorValueKind.PER_EMPLOYEE,
            UnitFamily.PER_SHARE: FactorValueKind.PER_SHARE,
            UnitFamily.RATIO: FactorValueKind.RATIO,
            UnitFamily.PERCENTAGE: FactorValueKind.PERCENTAGE,
            UnitFamily.COUNT: FactorValueKind.COUNT,
            UnitFamily.TIME_YEARS: FactorValueKind.TIME_YEARS,
        }
        return mapping.get(spec.unit_family, FactorValueKind.RATIO)
    return FactorValueKind.RATIO


def resolve_factor_catalog_entry(key: str, unit: str | None = None) -> FactorCatalogEntry:
    """Return the canonical catalog entry or synthesize one for dynamic `mart.metric_node_values` factors."""
    if entry := FACTOR_CATALOG.get(key):
        return entry
    human = key.replace("_", " ").replace("-", " ").title()
    short = human if len(human) <= 22 else f"{human[:21]}…"
    spec = METRICS.get(key)
    return FactorCatalogEntry(
        key=key,
        label=human,
        short_label=short,
        category_id="extended_factors",
        tags=("Extended", "Dynamic"),
        node_kind=FactorNodeKind.DERIVED,
        value_kind=_infer_value_kind(key, unit),
        default_sort="desc",
        rankable=True,
        source_field_keys=(key,),
        description=spec.description if spec else f"Materialized factor node `{key}`.",
    )


def leaf_source_fields_for_factor(key: str) -> tuple[str, ...]:
    """Recursively collect normalized observation payload field keys consumed by a factor."""
    seen: list[str] = []
    visiting: set[str] = set()

    def _walk(cur_key: str) -> None:
        if cur_key in visiting:
            return
        visiting.add(cur_key)
        entry = FACTOR_CATALOG.get(cur_key)
        if entry is None:
            if cur_key not in seen:
                seen.append(cur_key)
            visiting.remove(cur_key)
            return
        if entry.source_field_keys:
            for fk in entry.source_field_keys:
                if fk not in seen:
                    seen.append(fk)
        for child_key in entry.children:
            _walk(child_key)
        visiting.remove(cur_key)

    _walk(key)
    return tuple(seen)
