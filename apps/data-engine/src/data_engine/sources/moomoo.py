"""Moomoo OpenD Quote API read-only client."""

import json
import logging
import socket
from collections.abc import Iterator
from contextlib import contextmanager

import moomoo

from data_engine.config import settings
from data_engine.datahub.fetch_key import FetchKey
from data_engine.sources.gateway import record_call
from data_engine.sources.moomoo_ledger import gate, normalize_stock_uri, stored_history_kl_quota

logger = logging.getLogger(__name__)


class MoomooConnectionError(Exception):
    pass


class MoomooSymbolNotFoundError(Exception):
    """Raised when Moomoo reports that the requested ticker symbol does not exist or is delisted."""


_SYMBOL_NOT_FOUND_MARKERS = ("unknown stock", "invalid stock")


def _is_symbol_not_found(detail: str) -> bool:
    lowered = detail.lower()
    return any(marker in lowered for marker in _SYMBOL_NOT_FOUND_MARKERS)


def _preflight_check(host: str, port: int, timeout: float = 3.0) -> None:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return
    except OSError as e:
        raise MoomooConnectionError(
            f"OpenD not reachable at {host}:{port} ({e}). OpenD must already be running and logged in."
        ) from e


@contextmanager
def connect() -> Iterator["moomoo.OpenQuoteContext"]:
    if not settings.moomoo_opend_host or not settings.moomoo_opend_port:
        raise RuntimeError("MOOMOO_OPEND_HOST / MOOMOO_OPEND_PORT are not configured")
    _preflight_check(settings.moomoo_opend_host, settings.moomoo_opend_port)
    ctx = moomoo.OpenQuoteContext(host=settings.moomoo_opend_host, port=settings.moomoo_opend_port)
    try:
        yield ctx
    finally:
        ctx.close()


def canonical_moomoo_bytes(payload) -> bytes:
    from data_engine.jsonable import to_jsonable

    return json.dumps(to_jsonable(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _call(ctx, endpoint: str, caller: str, fn, *, identity: FetchKey, request_uri: str | None = None):
    gate(endpoint, caller, request_uri=request_uri)
    with record_call(
        "moomoo", endpoint, identity=identity, caller=caller, request_uri=normalize_stock_uri(request_uri)
    ) as call:
        try:
            result = fn(ctx)
        except Exception as e:
            call.fail(f"{type(e).__name__}: {e}")
            raise MoomooConnectionError(f"{endpoint} raised: {e}") from e
        ret, rest = result[0], result[1:]
        ok = ret == moomoo.RET_OK
        raw: bytes | None = None
        if ok:
            try:
                raw = canonical_moomoo_bytes(rest[0] if len(rest) == 1 else rest)
            except Exception:
                raw = None
        call.observe(status_code=int(ret) if isinstance(ret, int) else None, body=raw)
        if not ok:
            call.fail(str(rest[0] if rest else "unknown error"))
    if not ok:
        detail = str(rest[0] if rest else "unknown error")
        if _is_symbol_not_found(detail):
            raise MoomooSymbolNotFoundError(f"{endpoint} failed: {detail}")
        raise MoomooConnectionError(f"{endpoint} failed: {detail}")
    return rest[0] if len(rest) == 1 else rest


def _call_method(ctx, method: str, *args, caller: str = "probe_moomoo_capabilities", identity: FetchKey, **kwargs):
    return _call(ctx, method, caller, lambda c: getattr(c, method)(*args, **kwargs), identity=identity)


def get_analyst_consensus(ctx, code: str, *, caller: str = "probe_moomoo_capabilities", identity: FetchKey):
    return _call_method(ctx, "get_research_analyst_consensus", code, caller=caller, identity=identity)


def get_rating_summary(
    ctx,
    code: str,
    *,
    analyst_dimension: bool = True,
    uid: str | None = None,
    num: int | None = None,
    next_key: str | None = None,
    caller: str = "probe_moomoo_capabilities",
    identity: FetchKey,
):
    return _call_method(
        ctx,
        "get_research_rating_summary",
        code,
        rating_dimension_type=2 if analyst_dimension else 1,
        uid=uid,
        num=num,
        next_key=next_key,
        caller=caller,
        identity=identity,
    )


def get_financials_statements(
    ctx,
    code: str,
    *,
    statement_type: "moomoo.FinancialStatementsType" = None,
    financial_type: "moomoo.F10Type" = None,
    num: int = 50,
    next_key: str | None = None,
    caller: str = "probe_moomoo_capabilities",
    identity: FetchKey,
):
    return _call_method(
        ctx,
        "get_financials_statements",
        code,
        statement_type=statement_type,
        financial_type=financial_type,
        num=num,
        next_key=next_key,
        caller=caller,
        identity=identity,
    )


def _proto_fields(message) -> dict:
    """Return the set fields of a vendor proto message by field name; an unset field is absent, not zero."""
    out: dict = {}
    for field, value in message.ListFields():
        if field.type == field.TYPE_MESSAGE:
            out[field.name] = [_proto_fields(v) for v in value] if field.is_repeated else _proto_fields(value)
        else:
            out[field.name] = list(value) if field.is_repeated else value
    return out


def _earnings_calendar_items(response) -> tuple[int, str, list[dict] | None]:
    if response.retType != moomoo.RET_OK:
        error_code = f" errCode {response.errCode}" if response.HasField("errCode") else ""
        return moomoo.RET_ERROR, f"retType {response.retType}{error_code}: {response.retMsg}", None
    return moomoo.RET_OK, "", [_proto_fields(item) for item in response.s2c.itemList]


def get_earnings_calendar(
    ctx,
    market: str,
    *,
    begin_date: str,
    end_date: str,
    caller: str = "probe_moomoo_capabilities",
    identity: FetchKey,
) -> list[dict]:
    """Fetch the reporting events of `market` from `begin_date` to `end_date` (at most 7 days apart).

    Each item keeps its full `estimateList`. The SDK table keeps one EPS pair and drops `periodType` and `currency`.
    """
    from moomoo.quote.quote_query import GetEarningsCalendarQuery

    def _invoke(c):
        query = c._get_sync_query_processor(GetEarningsCalendarQuery.pack_req, _earnings_calendar_items)
        ret, msg, items = query(
            market=market,
            sort_type=None,
            begin_date=begin_date,
            end_date=end_date,
            filter_list=None,
            conn_id=c.get_sync_conn_id(),
        )
        return (ret, items) if ret == moomoo.RET_OK else (ret, msg)

    return _call(ctx, "get_earnings_calendar", caller, _invoke, identity=identity, request_uri=f"moomoo://{market}")


def get_history_kline(
    ctx,
    code: str,
    *,
    start: str,
    end: str,
    max_count: int = 30,
    caller: str = "moomoo_origin",
    identity: FetchKey,
):
    """Fetch unadjusted regular-session daily bars `(bars, page_req_key)` for `code` in `[start, end]`."""
    page_req_key: list = [None]

    def _invoke(c):
        res = c.request_history_kline(
            code,
            start=start,
            end=end,
            ktype=moomoo.KLType.K_DAY,
            autype=moomoo.AuType.NONE,
            fields=[moomoo.KL_FIELD.ALL],
            max_count=max_count,
            extended_time=False,
        )
        if isinstance(res, tuple) and len(res) >= 3:
            page_req_key[0] = res[2]
            return (res[0], res[1])
        return res

    if stored_history_kl_quota() is None and hasattr(ctx, "get_history_kl_quota"):
        try:
            get_history_kl_quota(
                ctx,
                caller=caller,
                identity=FetchKey("moomoo", "get_history_kl_quota", f"kline_quota:{code}", identity.as_of),
            )
        except Exception:
            logger.warning("Could not refresh moomoo historical kline quota reading", exc_info=True)

    bars = _call(ctx, "request_history_kline", caller, _invoke, request_uri=f"moomoo://{code}", identity=identity)
    return bars, page_req_key[0]


def get_history_kl_quota(ctx, *, caller: str = "moomoo_origin", identity: FetchKey):
    res = _call(
        ctx, "get_history_kl_quota", caller, lambda c: c.get_history_kl_quota(get_detail=False), identity=identity
    )
    if isinstance(res, (tuple, list)) and len(res) >= 2:
        try:
            from data_engine.sources.moomoo_ledger import store_history_kl_quota

            store_history_kl_quota(int(res[0]) + int(res[1]))
        except Exception:
            logger.warning("Failed to store moomoo get_history_kl_quota reading", exc_info=True)
    return res
