"""CF-6 tests for llm_agent async backoff, reusable AsyncClient, and Z.AI terminal code 1312 (#1745)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

import httpx2
import pytest
from data_engine.datahub.fetch_key import FetchKey
from data_engine.sources import gateway, llm, llm_agent, model_decoding, model_policy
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
    retry_cap = llm_agent._GatewayCapability(
        budget=budget,
        pacer=None,
        identity=FetchKey("zhipu", "chat.completions", "symbol:TEST", "2026-12-09"),
        caller="test",
        request_uri="https://api.z.ai/api/coding/paas/v4/chat/completions",
        request_params={},
        default_model="glm-5.3-flash",
        answer_required=True,
        captured=captured,
    )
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


@pytest.mark.parametrize("provider", ["zai", "openai-compatible"])
def test_llm_agent_reuses_single_async_client_across_retries(
    call_ledger: list[Any], monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    """CF-6: When transport is None, SDK dispatches by provider and reuses/closes one AsyncClient across retries."""
    created_async_clients: list[Any] = []
    post_calls: list[str] = []
    sleep_waits: list[float] = []
    closed_count = 0

    responses = iter(
        [
            (429, json.dumps({"error": {"code": "1302", "message": "rate limited"}}).encode()),
            (
                200,
                json.dumps(
                    {
                        "id": "chat-1",
                        "object": "chat.completion",
                        "created": 1,
                        "model": "glm-5.3-flash",
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {
                                    "role": "assistant",
                                    "content": '{"value": 42, "candidate_index": 0, "reason": "ok"}',
                                },
                            }
                        ],
                        "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
                    }
                ).encode(),
            ),
        ]
    )

    class _MockTransport(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            await request.aread()
            post_calls.append(str(request.url))
            status, body = next(responses)
            return httpx2.Response(status, content=body, headers={"content-type": "application/json"})

    orig_async_client = httpx2.AsyncClient

    class _TrackedAsyncClient(orig_async_client):  # type: ignore[misc,valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = _MockTransport()
            super().__init__(*args, **kwargs)
            created_async_clients.append(self)

        async def aclose(self) -> None:
            nonlocal closed_count
            closed_count += 1
            await super().aclose()

    monkeypatch.setattr(llm.settings, "llm_api_key", "test-key")
    monkeypatch.setattr(llm.settings, "llm_provider", provider)
    monkeypatch.setattr(llm.settings, "llm_base_url", "https://api.z.ai/api/coding/paas/v4")
    monkeypatch.setattr(model_policy, "jitter", lambda: 0.0)
    monkeypatch.setattr(model_policy, "sleep", lambda s: sleep_waits.append(s))
    monkeypatch.setattr(httpx2, "AsyncClient", _TrackedAsyncClient)

    with gateway.run_scope(f"dagster:run-reuse-{provider}"):
        inv = llm.invoke(
            None,
            task=llm.HEADCOUNT_TASK,
            cik=320193,
            accession=f"0000320193-26-{provider}",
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
    assert closed_count >= 1


def test_wire_format_text_omits_response_format_and_unifies_lock_key_across_decoding() -> None:
    text_task = llm.ModelTask(
        prompt_version="text:v1",
        instructions="Output HTML only.",
        response_schema={"type": "string"},
        wire_format="text",
    )
    req_v1 = llm.build_chat_request(text_task, "prompt body", model="glm-5.3-flash", decoding=model_decoding.V1)
    req_v2 = llm.build_chat_request(text_task, "prompt body", model="glm-5.3-flash", decoding=model_decoding.V2)
    req_other = llm.build_chat_request(text_task, "other prompt", model="glm-5.3-flash", decoding=model_decoding.V1)
    assert "response_format" not in req_v1
    assert "response_format" not in req_v2
    assert llm._lock_question_key(req_v1) == llm._lock_question_key(req_v2)
    assert llm._lock_question_key(req_v1) != llm._lock_question_key(req_other)


def test_invoke_validate_decision_marks_invalid_before_persist_and_skips_poisoned_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(llm.settings, "llm_api_key", "test-key")
    monkeypatch.setattr(llm.settings, "llm_small_model", "glm-5.3-flash")
    task = llm.ModelTask(
        prompt_version="card:v1",
        instructions="Output HTML.",
        response_schema={"type": "string"},
        wire_format="text",
    )
    stored_rows: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
    calls = 0

    class _DummyCur:
        def __init__(self, row: Any = None) -> None:
            self._row = row

        def fetchone(self) -> Any:
            return self._row

    class _FakeConn:
        autocommit = False

        def execute(self, sql: str, params: Any = None) -> _DummyCur:
            low = " ".join(sql.lower().split())
            if "from staging.model_invocations" in low:
                assert "coalesce(decision ->> 'outcome', 'accepted') <> 'invalid'" in low
                for inv_id, sha, dec, req in stored_rows:
                    if dec.get("outcome") != "invalid" and sha in params:
                        return _DummyCur((inv_id, dec, "rsha", 10, 5, sha, "zhipu", req["model"], req["model"]))
                return _DummyCur(None)
            if "insert into staging.model_invocations" in low:
                stored_rows.append((params[0], params[11], json.loads(params[17]), json.loads(params[18])))
            return _DummyCur(None)

    def _transport(_url: str, _headers: dict[str, str], _body: bytes) -> tuple[int, bytes]:
        nonlocal calls
        calls += 1
        html = "<html><body>bad</body></html>" if calls == 1 else "<html><body>good card</body></html>"
        payload = {
            "model": "glm-5.3-flash",
            "choices": [{"finish_reason": "stop", "message": {"content": html}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
        }
        return 200, json.dumps(payload).encode("utf-8")

    def _validate(dec: dict[str, Any]) -> list[str]:
        return [] if "good card" in str(dec.get("html") or "") else ["missing_content"]

    conn = _FakeConn()
    with gateway.run_scope("dagster:run-validate-1"):
        first = llm.invoke(
            conn,
            task=task,
            cik=None,
            subject_key="card:1",
            accession="card:1",
            user_content="make card",
            caller="test",
            standard="xhs_card",
            parse=lambda c: {"html": c, "reason": "ok", "outcome": "accepted"},
            refusal=lambda msg: {"html": "", "reason": msg, "outcome": "invalid"},
            validate_decision=_validate,
            transport=_transport,
        )
    assert first.decision["outcome"] == "invalid"
    assert first.decision["validation_errors"] == ["missing_content"]
    assert stored_rows[0][2]["outcome"] == "invalid"

    # Next invocation must NOT replay the poisoned invalid row and must execute live (calls == 2).
    with gateway.run_scope("dagster:run-validate-2"):
        second = llm.invoke(
            conn,
            task=task,
            cik=None,
            subject_key="card:1",
            accession="card:1",
            user_content="make card",
            caller="test",
            standard="xhs_card",
            parse=lambda c: {"html": c, "reason": "ok", "outcome": "accepted"},
            refusal=lambda msg: {"html": "", "reason": msg, "outcome": "invalid"},
            validate_decision=_validate,
            transport=_transport,
        )
    assert calls == 2
    assert second.replayed is False
    assert second.decision["outcome"] == "accepted"

    # Third invocation cleanly replays the accepted row without hitting transport.
    with gateway.run_scope("dagster:run-validate-3"):
        third = llm.invoke(
            conn,
            task=task,
            cik=None,
            subject_key="card:1",
            accession="card:1",
            user_content="make card",
            caller="test",
            standard="xhs_card",
            parse=lambda c: {"html": c, "reason": "ok", "outcome": "accepted"},
            refusal=lambda msg: {"html": "", "reason": msg, "outcome": "invalid"},
            validate_decision=_validate,
            transport=_transport,
        )
    assert calls == 2
    assert third.replayed is True
    assert third.decision["outcome"] == "accepted"


def test_chat_completions_url_respects_provider_and_retries_model_connection_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from data_engine.config import Settings
    from pydantic_ai.exceptions import ModelConnectionError

    assert Settings(_env_file=None).llm_base_url == "https://api.z.ai/api/coding/paas/v4"
    assert llm_agent._chat_completions_url(None, "openai") == "https://api.openai.com/v1/chat.completions"
    assert llm_agent._chat_completions_url(None, "openrouter") == "https://openrouter.ai/api/v1/chat.completions"
    assert llm_agent._chat_completions_url(None, "zai") == "https://api.z.ai/api/coding/paas/v4/chat.completions"
    assert llm_agent._chat_completions_url(None, "openai-compatible") == "chat.completions"
    assert llm_agent._chat_completions_url(None, "custom") == "chat.completions"

    spec = model_policy.retry_spec().model_copy(
        update={"max_attempts": 3, "deadline_seconds": 30.0, "base_delay_seconds": 0.1, "jitter_percent": 0}
    )
    budget = model_policy.RetryBudget(spec=spec)
    budget.begin_attempt()
    cap = llm_agent._GatewayCapability(
        budget=budget,
        pacer=None,
        identity=FetchKey("zhipu", "chat.completions", "symbol:TEST", "2026-12-09"),
        caller="test",
        request_uri="https://api.openai.com/v1/chat/completions",
        request_params={},
        default_model="gpt-4o",
        answer_required=True,
        captured=llm_agent._Captured(),
    )
    sleeps: list[float] = []
    monkeypatch.setattr(model_policy, "sleep", sleeps.append)
    monkeypatch.setattr(model_policy, "jitter", lambda: 0.0)
    with pytest.raises(RetryModelRequest):
        asyncio.run(
            cap.on_model_request_error(None, request_context=None, error=ModelConnectionError("gpt-4o", "conn reset"))
        )
    assert len(sleeps) == 1


def test_invoke_uses_transaction_savepoint_even_when_autocommit_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(llm.settings, "llm_api_key", "test-key")
    monkeypatch.setattr(llm.settings, "llm_small_model", "glm-5.3-flash")
    task = llm.ModelTask(
        prompt_version="card:v1",
        instructions="Output HTML.",
        response_schema={"type": "string"},
        wire_format="text",
    )

    class _TxCtx:
        def __init__(self, conn: _TxConn) -> None:
            self._conn = conn

        def __enter__(self) -> _TxCtx:
            self._conn.tx_entered += 1
            return self

        def __exit__(self, exc_type: Any, _exc: Any, _tb: Any) -> None:
            if exc_type is not None:
                self._conn.tx_rolled_back += 1

    class _TxConn:
        autocommit = False

        def __init__(self, *, fail_insert: bool = False) -> None:
            self.tx_entered = 0
            self.tx_rolled_back = 0
            self.fail_insert = fail_insert

        def transaction(self) -> _TxCtx:
            return _TxCtx(self)

        def execute(self, sql: str, _params: Any = None) -> Any:
            if self.fail_insert and "insert into staging.model_invocations" in sql.lower():
                raise RuntimeError("simulated insert SQL failure")
            return type("_Cur", (), {"fetchone": staticmethod(lambda: None)})()

    def _transport(_url: str, _headers: dict[str, str], _body: bytes) -> tuple[int, bytes]:
        payload = {
            "model": "glm-5.3-flash",
            "choices": [{"finish_reason": "stop", "message": {"content": "<html>ok</html>"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
        }
        return 200, json.dumps(payload).encode("utf-8")

    ok_conn = _TxConn(fail_insert=False)
    with gateway.run_scope("dagster:run-tx-ok"):
        out = llm.invoke(
            ok_conn,
            task=task,
            cik=None,
            subject_key="card:tx-ok",
            accession="card:tx-ok",
            user_content="make card",
            caller="test",
            standard="xhs_card",
            parse=lambda c: {"html": c, "outcome": "accepted"},
            refusal=lambda msg: {"html": "", "reason": msg, "outcome": "invalid"},
            transport=_transport,
        )
    assert out.decision["outcome"] == "accepted"
    assert ok_conn.tx_entered == 1
    assert ok_conn.tx_rolled_back == 0

    err_conn = _TxConn(fail_insert=True)
    with gateway.run_scope("dagster:run-tx-err"), pytest.raises(RuntimeError, match="simulated insert SQL failure"):
        llm.invoke(
            err_conn,
            task=task,
            cik=None,
            subject_key="card:tx-err",
            accession="card:tx-err",
            user_content="make card",
            caller="test",
            standard="xhs_card",
            parse=lambda c: {"html": c, "outcome": "accepted"},
            refusal=lambda msg: {"html": "", "reason": msg, "outcome": "invalid"},
            transport=_transport,
        )
    assert err_conn.tx_entered == 1
    assert err_conn.tx_rolled_back == 1


def test_call_provider_records_scrubbed_http_error_digest_and_nested_code(
    call_ledger: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """_GatewayCapability records error body hashes both before and after create_llm_agent scrubs SdkModelHTTPError."""
    error_obj = {"code": "1312", "type": "quota_exceeded", "message": "secret prompt echo"}
    raw_body = json.dumps({"error": error_obj}).encode("utf-8")
    expected_unwrapped = json.dumps(error_obj, ensure_ascii=False).encode("utf-8")

    class _ErrorTransport(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            await request.aread()
            return httpx2.Response(400, content=raw_body, headers={"content-type": "application/json"})

    orig_async_client = httpx2.AsyncClient

    class _TrackedAsyncClient(orig_async_client):  # type: ignore[misc,valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = _ErrorTransport()
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(llm.settings, "llm_api_key", "test-key")
    monkeypatch.setattr(llm.settings, "llm_provider", "openai-compatible")
    monkeypatch.setattr(llm.settings, "llm_base_url", "https://api.z.ai/api/coding/paas/v4")
    monkeypatch.setattr(httpx2, "AsyncClient", _TrackedAsyncClient)

    with gateway.run_scope("dagster:run-scrubbed-err"), pytest.raises(llm.ModelHTTPError) as exc_info:
        llm.invoke(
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
            transport=None,
        )

    assert "secret prompt echo" not in str(exc_info.value)
    assert len(call_ledger) == 1
    rec = call_ledger[0]
    assert rec.status_code == 400
    assert rec.provider_code == "1312"
    assert rec.byte_length == len(expected_unwrapped)
    assert rec.payload_sha256 == hashlib.sha256(expected_unwrapped).hexdigest()

    # Also verify pre-scrubbed SdkModelHTTPError (body=None, response_sha256/response_byte_length set by SDK).
    call_ledger.clear()
    scrubbed_err = SdkModelHTTPError(status_code=503, model_name="glm-5.3-flash", body=None)
    scrubbed_sha = hashlib.sha256(raw_body).hexdigest()
    scrubbed_err.provider_error_code = "1312"  # type: ignore[attr-defined]
    scrubbed_err.response_sha256 = scrubbed_sha  # type: ignore[attr-defined]
    scrubbed_err.response_byte_length = len(raw_body)  # type: ignore[attr-defined]

    from pydantic_ai.models import Model

    class _PreScrubbedModel(Model):
        @property
        def model_name(self) -> str:
            return "glm-5.3-flash"

        @property
        def system(self) -> str:
            return "openai"

        async def request(self, *_args: Any, **_kwargs: Any) -> Any:
            raise scrubbed_err

    cap = llm_agent._GatewayCapability(
        budget=model_policy.RetryBudget(spec=model_policy.retry_spec()),
        pacer=None,
        identity=FetchKey("zhipu", "chat.completions", "symbol:TEST", "2026-12-16"),
        caller="test",
        request_uri="https://api.z.ai/api/coding/paas/v4/chat.completions",
        request_params={},
        default_model="glm-5.3-flash",
        answer_required=True,
        captured=llm_agent._Captured(),
    )
    wrapper = cap.get_wrapper_model(_PreScrubbedModel())
    with gateway.run_scope("dagster:run-prescrubbed"), pytest.raises(SdkModelHTTPError):
        asyncio.run(wrapper.request([], None, None))

    assert len(call_ledger) == 1
    assert call_ledger[0].status_code == 503
    assert call_ledger[0].provider_code == "1312"
    assert call_ledger[0].payload_sha256 == scrubbed_sha
    assert call_ledger[0].byte_length == len(raw_body)
