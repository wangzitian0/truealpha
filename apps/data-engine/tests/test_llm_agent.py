"""CF-6 tests for llm_agent async backoff, reusable AsyncClient, and Z.AI terminal code 1312 (#1745)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from data_engine.sources import gateway, llm, llm_agent, model_policy
from pydantic_ai.exceptions import ModelHTTPError as SdkModelHTTPError
from pydantic_ai.exceptions import RetryModelRequest

pytestmark = pytest.mark.contract


def test_seat_retry_backoff_does_not_block_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """CF-6: Async backoff awaits asyncio.sleep so concurrent coroutines keep ticking."""
    captured = llm_agent._Captured(status=429, provider_code="1302")
    spec = model_policy.retry_spec().model_copy(
        update={
            "max_attempts": 3,
            "deadline_seconds": 30.0,
            "base_delay_seconds": 0.25,
            "jitter_percent": 0,
        }
    )
    budget = model_policy.RetryBudget(spec=spec)
    budget.begin_attempt()
    retry_cap = llm_agent._SeatRetry(budget, captured)
    monkeypatch.setattr(model_policy, "jitter", lambda: 0.0)

    async def _run() -> int:
        ticks = 0
        done = asyncio.Event()

        async def _heartbeat() -> None:
            nonlocal ticks
            while not done.is_set():
                ticks += 1
                await asyncio.sleep(0.05)

        hb = asyncio.create_task(_heartbeat())
        try:
            err = SdkModelHTTPError(status_code=429, model_name="glm-5.3-flash", body={})
            with pytest.raises(RetryModelRequest):
                await retry_cap.on_model_request_error(None, request_context=None, error=err)
        finally:
            done.set()
            await hb
        return ticks

    ticks = asyncio.run(_run())
    assert ticks >= 3


def test_llm_agent_terminal_1312_never_retries(call_ledger: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """CF-6: Provider code 1312 is terminal on HTTP 429 and HTTP 500 — 1 request, 0 retries."""
    monkeypatch.setattr(llm.settings, "llm_api_key", "test-key")
    monkeypatch.setattr(model_policy, "sleep", lambda _s: (_ for _ in ()).throw(AssertionError("must not sleep")))

    for http_status in (429, 500):
        call_ledger.clear()
        attempts: list[bytes] = []

        def fake_transport(_url: str, _headers: dict[str, str], body: bytes) -> tuple[int, bytes]:
            attempts.append(body)
            return http_status, json.dumps({"error": {"code": "1312", "message": "terminal quota"}}).encode()

        with gateway.run_scope(f"dagster:run-1312-{http_status}"), pytest.raises(llm.ModelHTTPError):
            llm.invoke(
                None,
                task=llm.HEADCOUNT_TASK,
                cik=320193,
                accession="0000320193-26-000001",
                user_content="[0] 100",
                caller="test",
                standard="headcount",
                parse=lambda raw: json.loads(raw),
                refusal=lambda msg: {"value": None, "reason": msg},
                persist=False,
                transport=fake_transport,
            )

        assert len(attempts) == 1
        assert len(call_ledger) == 1
        assert call_ledger[0].provider_code == "1312"


def test_llm_agent_reuses_single_async_client_across_retries(
    call_ledger: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """CF-6: When transport is None, call_provider creates and closes one httpx.AsyncClient across attempts."""
    created_async_clients: list[Any] = []
    post_calls: list[str] = []
    sleep_waits: list[float] = []
    closed_count = 0

    responses = iter(
        [
            SimpleNamespace(status_code=429, content=json.dumps({"error": {"code": "1302"}}).encode()),
            SimpleNamespace(
                status_code=200,
                content=json.dumps(
                    {
                        "model": "glm-5.3-flash",
                        "choices": [{"message": {"content": '{"value": 42, "candidate_index": 0, "reason": "ok"}'}}],
                        "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
                    }
                ).encode(),
            ),
        ]
    )

    class _FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs
            created_async_clients.append(self)

        async def post(self, url: str, *, content: bytes, headers: dict[str, str]) -> Any:
            del content, headers
            post_calls.append(url)
            return next(responses)

        async def aclose(self) -> None:
            nonlocal closed_count
            closed_count += 1

    class _ForbiddenSyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("sync httpx.Client must not be created")

    monkeypatch.setattr(llm.settings, "llm_api_key", "test-key")
    monkeypatch.setattr(model_policy, "jitter", lambda: 0.0)
    monkeypatch.setattr(model_policy, "sleep", lambda s: sleep_waits.append(s))
    monkeypatch.setattr(llm_agent.httpx, "Client", _ForbiddenSyncClient)
    monkeypatch.setattr(llm_agent.httpx, "AsyncClient", _FakeAsyncClient)

    with gateway.run_scope("dagster:run-reuse"):
        inv = llm.invoke(
            None,
            task=llm.HEADCOUNT_TASK,
            cik=320193,
            accession="0000320193-26-000002",
            user_content="[0] 42",
            caller="test",
            standard="headcount",
            parse=lambda raw: json.loads(raw),
            refusal=lambda msg: {"value": None, "reason": msg},
            persist=False,
        )

    assert inv.decision["value"] == 42
    assert len(created_async_clients) == 1
    assert len(post_calls) == 2
    assert len(sleep_waits) == 1
    assert closed_count == 1
