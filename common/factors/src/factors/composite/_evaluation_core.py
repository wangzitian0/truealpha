"""Shared PIT input, freshness, and remainder-balanced weight primitives for strategy evaluators (#1742)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from truealpha_contracts.fiscal_period import FiscalPeriod as AnnualFiscalPeriod
from truealpha_contracts.fiscal_period import parse_annual
from truealpha_contracts.strategy import DecimalQuantization

from factors.backtest.engine import equal_weights
from factors.measure import FiscalPeriod, Measure, measure_for_input_key


class LookAheadError(ValueError):
    """Input `knowable_at` exceeds `cutoff_at`."""


def _as_measure(
    key: str,
    raw: Measure | Decimal,
    *,
    subject: str,
    knowable_at: datetime | None,
    period: FiscalPeriod | None = None,
) -> Measure:
    if isinstance(raw, Measure):
        return raw
    return measure_for_input_key(key, raw, subject=subject, period=period, knowable_at=knowable_at)


@dataclass(frozen=True)
class IssuerInput:
    """One issuer's provenance-neutral factor inputs at a single cutoff."""

    issuer_id: str
    records: Mapping[str, tuple[Measure | Decimal, Decimal]]
    knowable_at: Mapping[str, datetime]
    periodic_records: Mapping[str, Mapping[str, tuple[Measure | Decimal, Decimal]]] = field(default_factory=dict)
    issuer_class: Any | None = None

    def __post_init__(self) -> None:
        def _wrap(
            key: str, raw: Measure | Decimal, conf: Decimal, period: FiscalPeriod | None = None
        ) -> tuple[Measure, Decimal]:
            return (
                _as_measure(key, raw, subject=self.issuer_id, period=period, knowable_at=self.knowable_at.get(key)),
                conf,
            )

        object.__setattr__(self, "records", MappingProxyType({k: _wrap(k, v, c) for k, (v, c) in self.records.items()}))
        object.__setattr__(
            self,
            "periodic_records",
            MappingProxyType(
                {
                    k: MappingProxyType({p: _wrap(k, v, c, p) for p, (v, c) in by_period.items()})
                    for k, by_period in self.periodic_records.items()
                }
            ),
        )


def _period_end_of(period: object) -> date | None:
    if isinstance(period, AnnualFiscalPeriod):
        return period.end
    if isinstance(period, date):
        return period
    if isinstance(period, tuple) and len(period) == 2 and isinstance(period[1], date):
        return period[1]
    if isinstance(period, str):
        if parsed := parse_annual(period):
            return parsed.end
        try:
            return date.fromisoformat(period)
        except ValueError:
            return None
    return None


def _resolve_bank_numerator_key(key: str, mapping: Mapping[str, object]) -> str:
    if key in mapping:
        return key
    if key in ("pre_provision_profit", "bank_net_revenue"):
        for fallback in ("pre_provision_profit", "gross_profit"):
            if fallback in mapping:
                return fallback
    return key


def assert_no_lookahead(issuer: IssuerInput, *, as_of: datetime) -> None:
    """Fail closed when any input `knowable_at` timestamp exceeds `as_of`."""
    for key, knowable_instant in issuer.knowable_at.items():
        if knowable_instant > as_of:
            raise LookAheadError(
                f"{issuer.issuer_id}: input {key!r} has knowable_at {knowable_instant.isoformat()} > cutoff {as_of.isoformat()}"
            )


def has_stale_required_input(
    issuer: IssuerInput,
    keys: Sequence[str],
    *,
    as_of: datetime,
    maximum_age: timedelta,
    resolve_key: Callable[[str, Mapping[str, Any]], str] | None = None,
) -> bool:
    """Validate PIT `knowable_at` presence and enforce `as_of - knowable_at <= maximum_age`."""
    assert_no_lookahead(issuer, as_of=as_of)
    resolved_keys = [resolve_key(key, issuer.knowable_at) if resolve_key is not None else key for key in keys]
    if unknown := [key for key in resolved_keys if key not in issuer.knowable_at]:
        raise ValueError(f"{issuer.issuer_id}: knowable_at lacks the required inputs {unknown}")
    return any(as_of - issuer.knowable_at[key] > maximum_age for key in resolved_keys)


def has_stale_period(
    issuer: IssuerInput,
    keys: Sequence[str],
    *,
    as_of: datetime,
    maximum_age: timedelta,
    resolve_key: Callable[[str, Mapping[str, Any]], str] | None = None,
) -> bool:
    """Enforce fiscal period end freshness (`cutoff_day - period_end <= maximum_age`)."""
    cutoff_day = as_of.astimezone(UTC).date()
    for key in keys:
        lookup = resolve_key(key, issuer.records) if resolve_key is not None else key
        record = issuer.records.get(lookup)
        if record is None or not isinstance(record[0], Measure):
            continue
        end = _period_end_of(record[0].period)
        if end is not None and (cutoff_day - end) > maximum_age:
            return True
    return False


def equal_weight_allocation(
    selected_issuer_ids: Sequence[str],
    quantization: DecimalQuantization,
) -> dict[str, Decimal]:
    """Allocate quantized equal weights whose sum equals exact 1 across `selected_issuer_ids`."""
    return equal_weights(selected_issuer_ids, quantization)
