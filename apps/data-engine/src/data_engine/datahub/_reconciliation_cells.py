"""Shared pure cell-reconciliation primitives for quality and confidence reports."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from truealpha_contracts.common import canonical_sha256
from truealpha_contracts.reconciliation import ReconciliationCell
from truealpha_contracts.universe import SubjectKind, SubjectRef

PRICE_BAR_FIELDS: tuple[str, ...] = ("open", "high", "low", "close", "volume")
FIELD_UNITS: dict[str, str] = {"open": "USD", "high": "USD", "low": "USD", "close": "USD", "volume": "shares"}
FINANCIAL_FACT_FUSION_FIELDS: dict[str, tuple[str, str]] = {
    "revenue": ("revenue", "revenue_period_end"),
    "gross_profit": ("gross_profit", "operating_period_end"),
    "net_income": ("net_income", "vintage.net_income.period_end"),
    "total_assets": ("total_assets", "vintage.total_assets.period_end"),
}
_ISO_CURRENCY = re.compile(r"[A-Z]{3}")


def utc_day(stamp: datetime) -> date:
    return stamp.astimezone(UTC).date()


def _reconciliation_cell(
    requirement: str,
    listing_id: str,
    field_name: str,
    semantics_prefix: str,
    unit: str,
    valid_from: date,
    valid_to: date,
) -> ReconciliationCell:
    return ReconciliationCell(
        requirement_id=f"data-requirement:{canonical_sha256({'requirement': requirement})}",
        subject=SubjectRef(kind=SubjectKind.LISTING, id=listing_id),
        field_name=field_name,
        field_semantics_id=f"field-semantics:{canonical_sha256({'field': f'{semantics_prefix}-{field_name}:v1'})}",
        unit=unit,
        valid_from=valid_from,
        valid_to=valid_to,
    )


def financial_fact_unit(payload: Mapping[str, Any]) -> str | None:
    currency = payload.get("currency")
    return currency if isinstance(currency, str) and _ISO_CURRENCY.fullmatch(currency) else None


def _payload_path(payload: Mapping[str, Any], path: str) -> Any:
    node: Any = payload
    for key in path.split("."):
        if not isinstance(node, Mapping):
            return None
        node = node.get(key)
    return node


def primary_financial_fields(payload: Mapping[str, Any]) -> dict[str, tuple[Decimal, date]]:
    out: dict[str, tuple[Decimal, date]] = {}
    for field_name, (value_key, period_path) in FINANCIAL_FACT_FUSION_FIELDS.items():
        value, period = payload.get(value_key), _payload_path(payload, period_path)
        if value is not None and isinstance(period, str):
            try:
                out[field_name] = (Decimal(str(value)), date.fromisoformat(period))
            except (ValueError, ArithmeticError):
                continue
    return out


def corroborating_financial_value(payload: Mapping[str, Any], field_name: str, period_end: date) -> Decimal | None:
    periods = payload.get("by_period_end")
    values = periods.get(period_end.isoformat()) if isinstance(periods, Mapping) else None
    if not isinstance(values, Mapping) or values.get(field_name) is None:
        return None
    try:
        return Decimal(str(values[field_name]))
    except ArithmeticError:
        return None
