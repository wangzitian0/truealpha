"""Capture and materialize analyst ratings for issuers (#771, init.md §0 q4)."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from numbers import Real
from typing import Any

from factors.base.analyst_track_record import (
    AnalystRatingItem,
    AnalystTrackRecord,
    _score_matured_rating,
    analyst_track_record,
)
from psycopg import Connection
from psycopg.types.json import Jsonb

from data_engine.datahub._helpers import (
    has_column,
    safe_case_id_part,
    single_origin_confidence,
    unbacked_status_values,
)
from data_engine.datahub.canonical_issuer import require_canonical_issuer_id
from data_engine.datahub.capture_core.source_registrations import SOURCE_RELIABILITY_PRIORS
from data_engine.datahub.fetch_key import FetchKey
from data_engine.jsonable import is_dataframe

__all__ = (
    "MAX_FAILURES_LOGGED",
    "AnalystRatingItem",
    "AnalystTrackRecord",
    "FetchFailure",
    "UniverseCapture",
    "analyst_track_record",
    "compute_per_analyst_summaries",
    "materialize_analyst_ratings",
    "materialize_universe_analyst_ratings",
    "parse_rating_summary",
)

log = logging.getLogger(__name__)

_INSERT_SQL = (
    "insert into mart.issuer_analyst_ratings ("
    "run_id, issuer_id, cutoff, consensus_rating, analysts_count, buy_count, hold_count, sell_count, "
    "confidence, reason_codes, extractor, availability_status, source_evidence_status"
    ") values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict (run_id, issuer_id) do update set "
    "cutoff = excluded.cutoff, consensus_rating = excluded.consensus_rating, analysts_count = excluded.analysts_count, "
    "buy_count = excluded.buy_count, hold_count = excluded.hold_count, sell_count = excluded.sell_count, "
    "confidence = excluded.confidence, reason_codes = excluded.reason_codes, extractor = excluded.extractor, "
    "availability_status = excluded.availability_status, source_evidence_status = excluded.source_evidence_status "
    "where not (mart.issuer_analyst_ratings.availability_status = 'available' "
    "and excluded.availability_status <> 'available' "
    "and exists (select 1 from unnest(excluded.reason_codes) as code where starts_with(code, 'fetch_error:')))"
)

_INSERT_WITH_TARGETS_SQL = (
    "insert into mart.issuer_analyst_ratings ("
    "run_id, issuer_id, cutoff, consensus_rating, analysts_count, buy_count, hold_count, sell_count, "
    "confidence, reason_codes, extractor, availability_status, source_evidence_status, "
    "target_price, target_high, target_low, track_record_score"
    ") values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict (run_id, issuer_id) do update set "
    "cutoff = excluded.cutoff, consensus_rating = excluded.consensus_rating, analysts_count = excluded.analysts_count, "
    "buy_count = excluded.buy_count, hold_count = excluded.hold_count, sell_count = excluded.sell_count, "
    "confidence = excluded.confidence, reason_codes = excluded.reason_codes, extractor = excluded.extractor, "
    "availability_status = excluded.availability_status, source_evidence_status = excluded.source_evidence_status, "
    "target_price = excluded.target_price, "
    "target_high = excluded.target_high, target_low = excluded.target_low, "
    "track_record_score = excluded.track_record_score "
    "where not (mart.issuer_analyst_ratings.availability_status = 'available' "
    "and excluded.availability_status <> 'available' "
    "and exists (select 1 from unnest(excluded.reason_codes) as code where starts_with(code, 'fetch_error:')))"
)

_INSERT_WITH_TARGETS_AND_ANALYSTS_SQL = (
    "insert into mart.issuer_analyst_ratings ("
    "run_id, issuer_id, cutoff, consensus_rating, analysts_count, buy_count, hold_count, sell_count, "
    "confidence, reason_codes, extractor, availability_status, source_evidence_status, "
    "target_price, target_high, target_low, track_record_score, analysts_json"
    ") values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb) on conflict (run_id, issuer_id) do update set "
    "cutoff = excluded.cutoff, consensus_rating = excluded.consensus_rating, analysts_count = excluded.analysts_count, "
    "buy_count = excluded.buy_count, hold_count = excluded.hold_count, sell_count = excluded.sell_count, "
    "confidence = excluded.confidence, reason_codes = excluded.reason_codes, extractor = excluded.extractor, "
    "availability_status = excluded.availability_status, source_evidence_status = excluded.source_evidence_status, "
    "target_price = excluded.target_price, "
    "target_high = excluded.target_high, target_low = excluded.target_low, "
    "track_record_score = excluded.track_record_score, "
    "analysts_json = excluded.analysts_json "
    "where not (mart.issuer_analyst_ratings.availability_status = 'available' "
    "and excluded.availability_status <> 'available' "
    "and exists (select 1 from unnest(excluded.reason_codes) as code where starts_with(code, 'fetch_error:')))"
)

_RATING_MIN = 1
_RATING_MAX = 5
_RATING_UNKNOWN = 0
MAX_FAILURES_LOGGED = 20


@dataclass(frozen=True)
class FetchFailure:
    ticker: str
    error: str


@dataclass(frozen=True)
class UniverseCapture:
    rows: int
    failures: tuple[FetchFailure, ...] = ()

    def lane_failure(self) -> str | None:
        if self.rows > 0 and len(self.failures) == self.rows:
            first = self.failures[0]
            return f"analyst ratings fetch failed for {len(self.failures)} of {self.rows} tickers; first error: {first.ticker}: {first.error}"
        return None


def _moomoo_rating_confidence(
    case_id: str,
    evidence_id: str,
    *,
    agreement: Decimal = Decimal("1"),
    sample_conformance: Decimal = Decimal("1"),
    reason: str = "reason:single_origin",
) -> Decimal:
    return single_origin_confidence(
        case_id=case_id,
        provider_id="origin:moomoo-ratings:v1",
        lineage="moomoo",
        evidence_id=evidence_id,
        agreement=agreement,
        sample_conformance=sample_conformance,
        reason_codes=(reason,),
    )


def _finite_decimal(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (Decimal, Real)):
        return None
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    return dec if dec.is_finite() else None


def _count_from_share(total: int, share: object) -> int:
    if share is None:
        return 0
    percent = _finite_decimal(share)
    if percent is None:
        raise ValueError(f"analyst share {share!r} is not a number")
    if not Decimal("0") <= percent <= Decimal("100"):
        raise ValueError(f"analyst share {percent} is outside 0 to 100 percent")
    return int((Decimal(total) * percent / Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _is_empty(payload: object) -> bool:
    if payload is None:
        return True
    if is_dataframe(payload):
        return bool(payload.empty)  # type: ignore[attr-defined]
    return isinstance(payload, (Mapping, list)) and not payload


def _whole_number(payload: Mapping[str, Any], key: str) -> int:
    value = payload[key]
    dec = _finite_decimal(value)
    if dec is None or dec != dec.to_integral_value():
        raise ValueError(f"moomoo {key} {value!r} is not a whole number")
    return int(dec)


def _optional_target(payload: Mapping[str, Any], *keys: str) -> Decimal | None:
    for key in keys:
        if (val := payload.get(key)) is not None and not isinstance(val, bool) and isinstance(val, Real):
            try:
                dec = Decimal(str(val))
                if dec.is_finite() and dec >= 0:
                    return dec
            except Exception:  # noqa: BLE001
                pass
    return None


def _target_stats(items: Sequence[AnalystRatingItem]) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    targets = [item.target_price for item in items if item.target_price is not None]
    if not targets:
        return None, None, None
    return max(targets), min(targets), sum(targets, start=Decimal(0)) / Decimal(len(targets))


def _consensus_confidence(company_id: str) -> Decimal:
    safe_company = safe_case_id_part(company_id, "issuer")
    return _moomoo_rating_confidence(f"analyst-consensus:{safe_company}", f"consensus:{safe_company}")


def _rating_row(
    issuer_id: str,
    consensus_rating: Decimal | None = None,
    analysts_count: int = 0,
    buy_count: int = 0,
    hold_count: int = 0,
    sell_count: int = 0,
    confidence: Decimal = Decimal("0"),
    availability_status: str = "unavailable",
    reason_codes: Sequence[str] = (),
    **extra: Any,
) -> dict[str, Any]:
    return {
        "issuer_id": issuer_id,
        "consensus_rating": consensus_rating,
        "analysts_count": analysts_count,
        "buy_count": buy_count,
        "hold_count": hold_count,
        "sell_count": sell_count,
        "confidence": confidence,
        "availability_status": availability_status,
        "reason_codes": list(reason_codes),
        **extra,
    }


def _consensus_row(payload: object, company_id: str) -> dict[str, Any] | None:
    if _is_empty(payload):
        return None
    if not isinstance(payload, Mapping):
        raise TypeError(f"get_research_analyst_consensus returned {type(payload).__name__}, expected a mapping")
    count = None if payload.get("total") is None else _whole_number(payload, "total")
    if count is not None and count < 0:
        raise ValueError(f"moomoo total {count} is negative")
    if count == 0:
        return None
    if count is None or payload.get("rating") is None:
        missing = [key for key in ("rating", "total") if payload.get(key) is None]
        raise ValueError(
            f"get_research_analyst_consensus payload lacks {' and '.join(missing)}; keys: {sorted(map(str, payload))}"
        )
    rating = _whole_number(payload, "rating")
    if not _RATING_MIN <= rating <= _RATING_MAX:
        if rating == _RATING_UNKNOWN:
            return None
        raise ValueError(f"moomoo rating {rating!r} is outside {_RATING_MIN} to {_RATING_MAX}")
    return _rating_row(
        company_id,
        Decimal(rating),
        count,
        _count_from_share(count, payload.get("buy")),
        _count_from_share(count, payload.get("hold")),
        _count_from_share(count, payload.get("sell")),
        _consensus_confidence(company_id),
        "available",
        target_high=_optional_target(payload, "target_high", "highest"),
        target_low=_optional_target(payload, "target_low", "lowest"),
        target_mean=_optional_target(payload, "target_mean", "average"),
    )


def _analyst_confidence(analyst_id: str, raw_sr: object) -> Decimal:
    sr_factor = Decimal("0.85")
    sr_dec = _finite_decimal(raw_sr)
    if sr_dec is not None:
        clamped = max(Decimal("0"), min(Decimal("100"), sr_dec))
        sr_factor = (Decimal("0.70") + Decimal("0.30") * (clamped / Decimal("100"))).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )
    safe_analyst = safe_case_id_part(analyst_id, "analyst")
    return _moomoo_rating_confidence(
        f"analyst:{safe_analyst}",
        f"analyst:{safe_analyst}",
        agreement=sr_factor,
        sample_conformance=Decimal("0.90"),
        reason="vendor_timestamp",
    )


def _valid_rating_point(r_item: object, cutoff_iso: str) -> tuple[str, int] | None:
    if not isinstance(r_item, Mapping):
        return None
    rec_date, raw_rating = r_item.get("recommendation_date_str"), r_item.get("rating")
    if not isinstance(rec_date, str) or len(rec_date) < 10 or rec_date[:10] > cutoff_iso:
        return None
    rating_dec = _finite_decimal(raw_rating)
    if rating_dec is None or rating_dec != rating_dec.to_integral_value():
        return None
    rating_int = int(rating_dec)
    return (rec_date[:10], rating_int) if _RATING_MIN <= rating_int <= _RATING_MAX else None


def parse_rating_summary(payload: object, *, as_of: datetime) -> list[AnalystRatingItem]:
    if (
        _is_empty(payload)
        or not isinstance(payload, Mapping)
        or not isinstance(summaries := payload.get("analyst_rating_summary_list"), list)
    ):
        return []
    cutoff_iso = as_of.date().isoformat()
    out: list[AnalystRatingItem] = []
    for entry in summaries:
        if not isinstance(entry, Mapping) or not isinstance(analyst_info := entry.get("analyst_info"), Mapping):
            continue
        analyst_id = str(analyst_info.get("analyst_id") or analyst_info.get("analyst_name") or "").strip()
        if not analyst_id or not isinstance(items := entry.get("rating_item_list"), list):
            continue
        points = [pt for item in items if (pt := _valid_rating_point(item, cutoff_iso)) is not None]
        if points:
            latest_date, latest_rating = max(points, key=lambda pt: pt[0])
            latest_entry = next(
                (
                    item
                    for item in items
                    if isinstance(item, Mapping) and str(item.get("recommendation_date_str") or "")[:10] == latest_date
                ),
                {},
            )
            rating_item = AnalystRatingItem(
                analyst_id=analyst_id,
                rating=latest_rating,
                target_price=_optional_target(latest_entry, "target_price", "price_target", "target"),
                confidence=_analyst_confidence(analyst_id, analyst_info.get("success_rate")),
            )
            try:
                object.__setattr__(
                    rating_item, "recommendation_at", datetime.fromisoformat(latest_date).replace(tzinfo=UTC)
                )
            except ValueError:
                pass
            out.append(rating_item)
    return out


_TRACK_HORIZON_DAYS = 90
_TRACK_WINDOW_DAYS = 7


def _load_pit_closes(connection: Connection[Any] | None, symbol: str, cutoff: datetime) -> list[tuple[date, Decimal]]:
    if connection is None or not hasattr(connection, "execute"):
        return []
    clean = symbol.removeprefix("US.").strip().upper()
    if not clean:
        return []
    rows = connection.execute(
        """
        select distinct on (trading_date) trading_date, close
        from staging.market_prices_daily
        where symbol = %s
          and close is not null
          and close > 0
          and adjust in ('splits', 'none')
          and trading_date <= %s
          and transaction_time <= %s
        order by trading_date asc, (adjust = 'splits') desc, recorded_at desc
        """,
        (clean, cutoff.astimezone(UTC).date(), cutoff),
    ).fetchall()
    out: list[tuple[date, Decimal]] = []
    for td, cl in rows or ():
        if isinstance(td, date) and cl is not None and (dec := _finite_decimal(cl)) is not None and dec > 0:
            out.append((td, dec))
    return out


def _first_close_on_or_after(closes: Sequence[tuple[date, Decimal]], target: date) -> Decimal | None:
    limit = target + timedelta(days=_TRACK_WINDOW_DAYS)
    for d, price in closes:
        if target <= d <= limit:
            return price
        if d > limit:
            break
    return None


def _last_close_on_or_before(closes: Sequence[tuple[date, Decimal]], target: date) -> Decimal | None:
    floor = target - timedelta(days=_TRACK_WINDOW_DAYS)
    best: Decimal | None = None
    for d, price in closes:
        if floor <= d <= target:
            best = price
        elif d > target:
            break
    return best


def _matured_items_for_entry(
    analyst_id: str,
    items: Sequence[Any],
    *,
    conf: Decimal,
    closes: Sequence[tuple[date, Decimal]],
    cutoff_day: date,
    cutoff_iso: str,
    horizon_days: int,
) -> list[AnalystRatingItem]:
    if not closes:
        return []
    matured: list[AnalystRatingItem] = []
    for raw_item in items:
        if (pt := _valid_rating_point(raw_item, cutoff_iso)) is None:
            continue
        rec_iso, rating_int = pt
        try:
            rec_day = date.fromisoformat(rec_iso)
        except ValueError:
            continue
        outcome_day = rec_day + timedelta(days=horizon_days)
        if outcome_day > cutoff_day:
            continue
        start_px = _first_close_on_or_after(closes, rec_day)
        end_px = _last_close_on_or_before(closes, outcome_day)
        if start_px is None or end_px is None or start_px <= 0:
            continue
        matured.append(
            AnalystRatingItem(
                analyst_id=analyst_id,
                rating=rating_int,
                target_price=_optional_target(raw_item, "target_price", "price_target", "target")
                if isinstance(raw_item, Mapping)
                else None,
                confidence=conf,
                knowable_at=datetime.combine(rec_day, datetime.min.time(), tzinfo=UTC),
                outcome_end=datetime.combine(outcome_day, datetime.min.time(), tzinfo=UTC),
                realized_return=(end_px - start_px) / start_px,
            )
        )
    return matured


def compute_matured_track_record(
    payload: object,
    *,
    closes: Sequence[tuple[date, Decimal]],
    entity_id: str,
    as_of: datetime,
    horizon_days: int = _TRACK_HORIZON_DAYS,
) -> Decimal | None:
    if (
        not closes
        or _is_empty(payload)
        or not isinstance(payload, Mapping)
        or not isinstance(summaries := payload.get("analyst_rating_summary_list"), list)
    ):
        return None
    cutoff_day = as_of.astimezone(UTC).date()
    cutoff_iso = cutoff_day.isoformat()
    matured: list[AnalystRatingItem] = []
    for entry in summaries:
        if not isinstance(entry, Mapping) or not isinstance(analyst_info := entry.get("analyst_info"), Mapping):
            continue
        analyst_id = str(analyst_info.get("analyst_id") or analyst_info.get("analyst_name") or "").strip()
        if not analyst_id or not isinstance(items := entry.get("rating_item_list"), list):
            continue
        conf = _analyst_confidence(analyst_id, analyst_info.get("success_rate"))
        matured.extend(
            _matured_items_for_entry(
                analyst_id,
                items,
                conf=conf,
                closes=closes,
                cutoff_day=cutoff_day,
                cutoff_iso=cutoff_iso,
                horizon_days=horizon_days,
            )
        )
    if not matured:
        return None
    return analyst_track_record(matured, entity_id=entity_id, as_of=as_of).track_record_score


def compute_per_analyst_summaries(
    payload: object,
    *,
    closes: Sequence[tuple[date, Decimal]],
    as_of: datetime,
    horizon_days: int = _TRACK_HORIZON_DAYS,
) -> list[dict[str, Any]]:
    """Build per-analyst rating and matured track-record summaries sorted by evidence depth."""
    if (
        _is_empty(payload)
        or not isinstance(payload, Mapping)
        or not isinstance(summaries := payload.get("analyst_rating_summary_list"), list)
    ):
        return []
    cutoff_day = as_of.astimezone(UTC).date()
    cutoff_iso = cutoff_day.isoformat()
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for entry in summaries:
        if not isinstance(entry, Mapping) or not isinstance(analyst_info := entry.get("analyst_info"), Mapping):
            continue
        analyst_id = str(analyst_info.get("analyst_id") or analyst_info.get("analyst_name") or "").strip()
        if not analyst_id or analyst_id in seen_ids or not isinstance(items := entry.get("rating_item_list"), list):
            continue
        points = [pt for item in items if (pt := _valid_rating_point(item, cutoff_iso)) is not None]
        if not points:
            continue
        seen_ids.add(analyst_id)
        analyst_name = str(analyst_info.get("analyst_name") or analyst_id).strip() or analyst_id
        raw_inst = (
            analyst_info.get("institution_name")
            or analyst_info.get("institution")
            or analyst_info.get("broker_name")
            or ""
        )
        institution = str(raw_inst).strip() or None
        latest_date, latest_rating = max(points, key=lambda pt: pt[0])
        latest_entry = next(
            (
                item
                for item in items
                if isinstance(item, Mapping) and str(item.get("recommendation_date_str") or "")[:10] == latest_date
            ),
            {},
        )
        latest_target = _optional_target(latest_entry, "target_price", "price_target", "target")
        conf = _analyst_confidence(analyst_id, analyst_info.get("success_rate"))
        matured = _matured_items_for_entry(
            analyst_id,
            items,
            conf=conf,
            closes=closes,
            cutoff_day=cutoff_day,
            cutoff_iso=cutoff_iso,
            horizon_days=horizon_days,
        )
        matured_calls = len(matured)
        if matured:
            hits = sum((_score_matured_rating(m) for m in matured), Decimal("0"))
            hit_rate: str | None = str(
                (hits / Decimal(matured_calls)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            )
            rets = [m.realized_return for m in matured if m.realized_return is not None]
            avg_ret: str | None = (
                str((sum(rets, Decimal("0")) / Decimal(len(rets))).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
                if rets
                else None
            )
        else:
            hit_rate = None
            avg_ret = None
        out.append(
            {
                "analyst_id": analyst_id,
                "analyst_name": analyst_name,
                "institution": institution,
                "latest_rating": latest_rating,
                "latest_date": latest_date,
                "latest_target_price": str(latest_target) if latest_target is not None else None,
                "matured_calls": matured_calls,
                "hit_rate": hit_rate,
                "avg_realized_return": avg_ret,
                "confidence": str(conf),
                "vendor_timestamp": True,
            }
        )
    out.sort(
        key=lambda row: (
            -int(row["matured_calls"]),
            -(Decimal(row["hit_rate"]) if row["hit_rate"] is not None else Decimal("-1")),
            str(row["analyst_name"]).lower(),
        )
    )
    return out[:50]


def _summaries_from_rating_items(rating_items: Sequence[AnalystRatingItem], *, as_of: datetime) -> list[dict[str, Any]]:
    by_analyst: dict[str, list[AnalystRatingItem]] = {}
    for item in rating_items:
        if item.analyst_id:
            by_analyst.setdefault(item.analyst_id, []).append(item)
    out: list[dict[str, Any]] = []
    for analyst_id, items in by_analyst.items():
        latest_item = max(
            items,
            key=lambda it: getattr(it, "recommendation_at", None) or it.knowable_at or datetime.min.replace(tzinfo=UTC),
        )
        latest_dt = getattr(latest_item, "recommendation_at", None) or latest_item.knowable_at
        matured = [
            it
            for it in items
            if it.outcome_end is not None and it.outcome_end <= as_of and it.realized_return is not None
        ]
        matured_calls = len(matured)
        if matured:
            hits = sum((_score_matured_rating(m) for m in matured), Decimal("0"))
            hit_rate: str | None = str(
                (hits / Decimal(matured_calls)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            )
            rets = [m.realized_return for m in matured if m.realized_return is not None]
            avg_ret: str | None = (
                str((sum(rets, Decimal("0")) / Decimal(len(rets))).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
                if rets
                else None
            )
        else:
            hit_rate = None
            avg_ret = None
        out.append(
            {
                "analyst_id": analyst_id,
                "analyst_name": analyst_id,
                "institution": None,
                "latest_rating": latest_item.rating,
                "latest_date": latest_dt.date().isoformat() if latest_dt is not None else None,
                "latest_target_price": str(latest_item.target_price) if latest_item.target_price is not None else None,
                "matured_calls": matured_calls,
                "hit_rate": hit_rate,
                "avg_realized_return": avg_ret,
                "confidence": str(latest_item.confidence),
                "vendor_timestamp": True,
            }
        )
    out.sort(key=lambda row: (-int(row["matured_calls"]), str(row["analyst_id"]).lower()))
    return out[:50]


def _fetch_error_row(company_id: str, exc: Exception) -> dict[str, Any]:
    return _rating_row(company_id, reason_codes=[f"fetch_error:{type(exc).__name__}"])


def _research_payload(ctx: Any, code: str, endpoint: str, fn: Callable[..., Any], **kwargs: Any) -> Any:
    from data_engine.sources import gateway
    from data_engine.sources.moomoo import canonical_moomoo_bytes

    key = FetchKey("moomoo", endpoint, f"symbol:{code.removeprefix('US.')}", gateway.utc_day())
    return json.loads(
        gateway.fetch_once(
            key,
            lambda identity: canonical_moomoo_bytes(
                fn(ctx, code, caller="capture_ticker_analyst_ratings", identity=identity, **kwargs)
            ),
        ).decode()
    )


def _fetch_rating_enrichment_with_payload(
    ctx: Any, code: str, *, as_of: datetime
) -> tuple[list[AnalystRatingItem], object | None]:
    from data_engine.sources.moomoo import get_rating_summary

    if not hasattr(ctx, "get_research_rating_summary"):
        return [], None
    try:
        payload = _research_payload(ctx, code, "get_research_rating_summary", get_rating_summary)
        return parse_rating_summary(payload, as_of=as_of), payload
    except Exception:  # noqa: BLE001
        return [], None


def _fetch_rating_enrichment(ctx: Any, code: str, *, as_of: datetime) -> list[AnalystRatingItem]:
    return _fetch_rating_enrichment_with_payload(ctx, code, as_of=as_of)[0]


def _ticker_row(
    ctx: Any,
    *,
    ticker: str,
    company_id: str,
    as_of: datetime,
    open_error: Exception | None,
    log_traceback: bool,
    connection: Connection[Any] | None = None,
) -> tuple[dict[str, Any] | AnalystTrackRecord, FetchFailure | None]:
    if ctx is None:
        if open_error is None:
            return analyst_track_record([], entity_id=company_id, as_of=as_of), None
        return _fetch_error_row(company_id, open_error), FetchFailure(
            ticker, f"{type(open_error).__name__}: {open_error}"
        )
    code = ticker if ticker.startswith("US.") else f"US.{ticker}"
    try:
        from data_engine.sources.moomoo import get_analyst_consensus

        payload = _research_payload(ctx, code, "get_research_analyst_consensus", get_analyst_consensus)
        consensus_row = _consensus_row(payload, company_id)
        summary_items, summary_payload = _fetch_rating_enrichment_with_payload(ctx, code, as_of=as_of)
    except Exception as exc:
        failure = FetchFailure(ticker=ticker, error=f"{type(exc).__name__}: {exc}")
        log.error(
            "analyst consensus fetch failed for %s (%s): %s", ticker, company_id, failure.error, exc_info=log_traceback
        )
        return _fetch_error_row(company_id, exc), failure
    if consensus_row is None and not summary_items:
        return analyst_track_record([], entity_id=company_id, as_of=as_of), None
    summary_rec = analyst_track_record(summary_items, entity_id=company_id, as_of=as_of) if summary_items else None
    closes = _load_pit_closes(connection, ticker, as_of) if summary_payload is not None else ()
    track_score = compute_matured_track_record(
        summary_payload,
        closes=closes,
        entity_id=company_id,
        as_of=as_of,
    )
    analysts_list = (
        compute_per_analyst_summaries(summary_payload, closes=closes, as_of=as_of)
        if summary_payload is not None
        else []
    )
    if track_score is None and summary_rec is not None:
        track_score = summary_rec.track_record_score
    high, low, mean = _target_stats(summary_items) if summary_items else (None, None, None)
    if consensus_row is None:
        assert summary_rec is not None
        return _rating_row(
            company_id,
            summary_rec.consensus_rating,
            summary_rec.ratings_count,
            summary_rec.buy_count,
            summary_rec.hold_count,
            summary_rec.sell_count,
            summary_rec.result.confidence,
            "available" if summary_rec.consensus_rating is not None else "unavailable",
            [*summary_rec.result.flags, "vendor_timestamp"],
            target_high=high,
            target_low=low,
            target_mean=mean,
            track_record_score=track_score,
            rating_items=list(summary_items),
            analysts=analysts_list,
        ), None
    if summary_items:
        assert summary_rec is not None
        if summary_rec.consensus_rating is not None:
            consensus_row["consensus_rating"] = summary_rec.consensus_rating
        for key, val in (("target_high", high), ("target_low", low), ("target_mean", mean)):
            if consensus_row.get(key) is None and val is not None:
                consensus_row[key] = val
        consensus_row["track_record_score"] = track_score
        consensus_row["rating_items"] = list(summary_items)
        consensus_row["analysts"] = analysts_list
        consensus_row["confidence"] = _moomoo_rating_confidence(
            f"consensus:{company_id}",
            f"consensus:{company_id}",
            agreement=min(item.confidence for item in summary_items),
            sample_conformance=Decimal("0.90"),
            reason="vendor_timestamp",
        )
        reasons = list(consensus_row["reason_codes"])
        if "vendor_timestamp" not in reasons:
            reasons.append("vendor_timestamp")
        consensus_row["reason_codes"] = reasons
    elif track_score is not None:
        consensus_row["track_record_score"] = track_score
        if analysts_list:
            consensus_row["analysts"] = analysts_list
    elif analysts_list:
        consensus_row["analysts"] = analysts_list
    return consensus_row, None


def _unpack_track_record(
    rec: AnalystTrackRecord, rating_items: Sequence[AnalystRatingItem] = ()
) -> tuple[
    Any, int, int, int, int, Decimal, list[str], str, Decimal | None, Decimal | None, Decimal | None, Decimal | None
]:
    avail = "available" if not rec.result.flags and rec.consensus_rating is not None else "unavailable"
    high, low, mean = _target_stats(rating_items) if rating_items else (None, None, None)
    return (
        rec.consensus_rating,
        rec.ratings_count,
        rec.buy_count,
        rec.hold_count,
        rec.sell_count,
        rec.result.confidence,
        list(rec.result.flags),
        avail,
        mean,
        high,
        low,
        rec.track_record_score,
    )


def materialize_analyst_ratings(
    connection: Connection[Any],
    *,
    run_id: str,
    cutoff: datetime | None = None,
    ratings_data: Sequence[dict[str, Any] | AnalystTrackRecord],
) -> int:
    as_of, source_status = unbacked_status_values(cutoff)
    store_targets = has_column(connection, "mart", "issuer_analyst_ratings", "target_price")
    store_analysts = store_targets and has_column(connection, "mart", "issuer_analyst_ratings", "analysts_json")
    for item in ratings_data:
        rating_items: Sequence[AnalystRatingItem] = ()
        analysts_list: list[dict[str, Any]] = []
        if isinstance(item, AnalystTrackRecord):
            issuer_id, extractor = item.entity_id, "origin:moomoo:v1"
            base_fields = _unpack_track_record(item)
            fields, extra = base_fields[:8], base_fields[8:]
        else:
            issuer_id, extractor = str(item["issuer_id"]), str(item.get("extractor", "origin:moomoo:v1"))
            if "ratings" in item:
                rating_items = item["ratings"]
                base_fields = _unpack_track_record(
                    analyst_track_record(rating_items, entity_id=issuer_id, as_of=as_of),
                    rating_items,
                )
                fields, extra = base_fields[:8], base_fields[8:]
            else:
                if isinstance(item.get("rating_items"), Sequence):
                    rating_items = item["rating_items"]
                raw_c, raw_conf = item.get("consensus_rating"), item.get("confidence")
                consensus_rating = Decimal(str(raw_c)) if raw_c is not None else None
                confidence = (
                    Decimal(str(raw_conf))
                    if raw_conf is not None
                    else (
                        SOURCE_RELIABILITY_PRIORS["origin:moomoo-ratings:v1"]
                        if consensus_rating is not None
                        else Decimal("0")
                    )
                )
                fields = (
                    consensus_rating,
                    int(item.get("analysts_count", 0)),
                    int(item.get("buy_count", 0)),
                    int(item.get("hold_count", 0)),
                    int(item.get("sell_count", 0)),
                    confidence,
                    list(item.get("reason_codes", [])),
                    str(
                        item.get("availability_status", "available" if consensus_rating is not None else "unavailable")
                    ),
                )
                high, low, mean = _target_stats(rating_items) if rating_items else (None, None, None)
                t_mean = item.get("target_price") if item.get("target_price") is not None else item.get("target_mean")
                target_mean = Decimal(str(t_mean)) if t_mean is not None else mean
                target_high = Decimal(str(item["target_high"])) if item.get("target_high") is not None else high
                target_low = Decimal(str(item["target_low"])) if item.get("target_low") is not None else low
                track_score = (
                    Decimal(str(item["track_record_score"])) if item.get("track_record_score") is not None else None
                )
                extra = (target_mean, target_high, target_low, track_score)
            explicit_analysts = item.get("analysts")
            if isinstance(explicit_analysts, Sequence) and not isinstance(explicit_analysts, (str, bytes)):
                analysts_list = [dict(a) for a in explicit_analysts if isinstance(a, Mapping)]
            elif rating_items:
                analysts_list = _summaries_from_rating_items(rating_items, as_of=as_of)
        canonical_id = require_canonical_issuer_id(issuer_id)
        if store_analysts:
            connection.execute(
                _INSERT_WITH_TARGETS_AND_ANALYSTS_SQL,
                (
                    run_id,
                    canonical_id,
                    as_of,
                    *fields[:-1],
                    extractor,
                    fields[-1],
                    source_status,
                    *extra,
                    Jsonb(analysts_list),
                ),
            )
        elif store_targets:
            connection.execute(
                _INSERT_WITH_TARGETS_SQL,
                (run_id, canonical_id, as_of, *fields[:-1], extractor, fields[-1], source_status, *extra),
            )
        else:
            connection.execute(
                _INSERT_SQL,
                (run_id, canonical_id, as_of, *fields[:-1], extractor, fields[-1], source_status),
            )
    return len(ratings_data)


def materialize_universe_analyst_ratings(
    connection: Connection[Any],
    *,
    run_id: str,
    cutoff: datetime,
    tickers: Mapping[str, str],
    ctx: Any | None = None,
    open_error: Exception | None = None,
) -> UniverseCapture:
    if ctx is None and open_error is not None:
        log.error(
            "analyst ratings fetch skipped, the moomoo context did not open: %s: %s",
            type(open_error).__name__,
            open_error,
        )
    fetched: list[dict[str, Any] | AnalystTrackRecord] = []
    failures: list[FetchFailure] = []
    for issuer_id, ticker in tickers.items():
        row, failure = _ticker_row(
            ctx,
            ticker=ticker,
            company_id=issuer_id,
            as_of=cutoff,
            open_error=open_error,
            log_traceback=len(failures) < MAX_FAILURES_LOGGED,
            connection=connection,
        )
        fetched.append(row)
        if failure is not None:
            failures.append(failure)
    rows = materialize_analyst_ratings(connection, run_id=run_id, cutoff=cutoff, ratings_data=fetched)
    return UniverseCapture(rows=rows, failures=tuple(failures))
