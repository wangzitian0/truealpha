"""Unit tests for TwelveDataClient SDK retry behavior."""

from __future__ import annotations

import json

import pytest
from data_engine.datahub.market_prices import (
    TwelveDataApiError,
    TwelveDataClient,
    TwelveDataRateLimitError,
)

pytestmark = pytest.mark.contract


def test_twelve_data_client_retries_http_200_rate_limit_via_sdk() -> None:
    sleeps: list[float] = []
    responses = [
        (200, json.dumps({"code": 429, "message": "You have run out of API credits"}).encode()),
        (200, json.dumps({"status": "ok", "values": [{"datetime": "2026-11-24", "close": "100.0"}]}).encode()),
    ]
    client = TwelveDataClient(
        api_key="test-key",
        transport_fn=lambda _url: responses.pop(0),
        sleep_fn=sleeps.append,
        max_retries=2,
        backoff_base=2.0,
    )
    payload = client.fetch_time_series("AAPL", "1day")
    assert payload["status"] == "ok"
    assert client.call_count == 2
    assert sleeps == [2.0]


def test_twelve_data_client_raises_after_exhausting_retries() -> None:
    sleeps: list[float] = []
    client = TwelveDataClient(
        api_key="test-key",
        transport_fn=lambda _url: (429, b'{"code": 429, "message": "rate limit"}'),
        sleep_fn=sleeps.append,
        max_retries=2,
        backoff_base=2.0,
    )
    with pytest.raises(TwelveDataRateLimitError, match="after 2 retries"):
        client.fetch_time_series("AAPL", "1day")
    assert client.call_count == 3
    assert sleeps == [2.0, 4.0]


def test_twelve_data_client_does_not_retry_http_400() -> None:
    sleeps: list[float] = []
    client = TwelveDataClient(
        api_key="test-key",
        transport_fn=lambda _url: (400, json.dumps({"status": "error", "code": 400, "message": "bad symbol"}).encode()),
        sleep_fn=sleeps.append,
        max_retries=3,
    )
    with pytest.raises(TwelveDataApiError, match="bad symbol"):
        client.fetch_time_series("BAD", "1day")
    assert client.call_count == 1
    assert sleeps == []


def test_market_price_adapter_weekend_settled_session_calibration() -> None:
    """Weekend or holiday runs compare Yahoo as_of against settled session before marking LOW_CONFIDENCE (#2058)."""
    from datetime import UTC, date, datetime
    from decimal import Decimal

    from data_engine.contracts.datahub import CaptureWorkItem
    from data_engine.contracts.obligation_reason_codes import ObligationReasonCode
    from data_engine.datahub.capture_core.executor import FetchSuccess
    from data_engine.datahub.capture_core.market_price_adapter import (
        MarketPriceAdapter,
        MarketPriceQuote,
        MarketPriceTarget,
    )

    target = MarketPriceTarget(
        symbol="AAPL",
        cutoff=date(2026, 12, 6),
        issuer_id="issuer:aapl",
        instrument_id="security:aapl",
        listing_id="listing:aapl",
        run_cutoff=datetime(2026, 12, 6, 22, 0, tzinfo=UTC),
    )
    work_item = CaptureWorkItem(
        campaign_id="capture-campaign:" + "1" * 64,
        source_request_id="source-request:" + "2" * 64,
        schedule_policy_id="schedule-policy:" + "3" * 64,
    )

    friday_quote = MarketPriceQuote(
        raw_bytes=b"{}",
        close=Decimal("100.0"),
        as_of=date(2026, 12, 4),
        knowable_at=datetime(2026, 12, 5, 0, 0, tzinfo=UTC),
    )
    fresh = MarketPriceAdapter({work_item.work_item_id: target}, lambda _s, _c: friday_quote).fetch(work_item)
    assert isinstance(fresh, FetchSuccess)
    assert fresh.failover_reason is None

    thursday_quote = MarketPriceQuote(
        raw_bytes=b"{}",
        close=Decimal("99.0"),
        as_of=date(2026, 12, 3),
        knowable_at=datetime(2026, 12, 4, 0, 0, tzinfo=UTC),
    )
    stale = MarketPriceAdapter({work_item.work_item_id: target}, lambda _s, _c: thursday_quote).fetch(work_item)
    assert isinstance(stale, FetchSuccess)
    assert stale.failover_reason is ObligationReasonCode.LOW_CONFIDENCE


def test_twelve_data_quote_fetcher_5xx_cooldown_short_circuits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Three consecutive Twelve Data 5xx responses trip a 60s local cooldown before recovering (#2058)."""
    import httpx
    from data_engine.datahub.capture_core import twelve_data_origin as origin

    now = [100.0]
    statuses: list[tuple[int, bytes]] = [
        (503, b'{"status": "error", "code": 503, "message": "upstream unavailable"}'),
        (503, b'{"status": "error", "code": 503, "message": "upstream unavailable"}'),
        (503, b'{"status": "error", "code": 503, "message": "upstream unavailable"}'),
        (200, b'{"symbol": "AAPL", "close": "101.25", "timestamp": 1796418000}'),
    ]

    class _FakeResponse:
        def __init__(self, status_code: int, content: bytes) -> None:
            self.status_code = status_code
            self.content = content

    class _FakeClient:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def get(self, *_args: object, **_kwargs: object) -> _FakeResponse:
            status_code, content = statuses.pop(0)
            return _FakeResponse(status_code, content)

    monkeypatch.setattr(origin.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: _FakeClient(**kwargs))

    fetcher = origin.TwelveDataQuoteFetcher("test-key")
    for idx in range(3):
        with pytest.raises(origin.TwelveDataVendorError):
            fetcher._get(origin._EOD_URL, {"symbol": f"SYM{idx}", "date": "2026-12-04"})
    assert fetcher._requests == 3

    with pytest.raises(origin.TwelveDataVendorError, match="cooldown active"):
        fetcher._get(origin._EOD_URL, {"symbol": "SYM3", "date": "2026-12-04"})
    assert fetcher._requests == 3

    now[0] += 61.0
    body = fetcher._get(origin._EOD_URL, {"symbol": "AAPL", "date": "2026-12-04"})
    assert b"101.25" in body
    assert fetcher._requests == 4
