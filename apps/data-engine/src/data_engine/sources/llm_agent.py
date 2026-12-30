"""The SDK agent path of the model call (#1745 Slice 2, converged in #2041).

Kept apart from `llm.py` so that importing `llm` does not load `openai` and `pydantic_ai` (about 50 MiB):
the Dagster code server imports `llm` at start and makes no model call.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
from contextlib import ExitStack
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx
import httpx2
from infra2_sdk.llm import DecodingSpec, LlmSettings, create_llm_agent
from infra2_sdk.telemetry import bind_log_context
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import ModelConnectionError, RetryModelRequest
from pydantic_ai.exceptions import ModelHTTPError as SdkModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage, UsageLimits

from data_engine.config import _DEFAULT_LLM_BASE_URL
from data_engine.datahub.fetch_key import FetchKey
from data_engine.sources import gateway, llm, model_policy
from data_engine.sources.gateway import record_call
from data_engine.sources.llm import (
    ENDPOINT,
    FINISH_REASON_CUT_OFF,
    SOURCE,
    ModelCapacityRefused,
    ModelTask,
    Transport,
    _cut_off,
    _request_bytes,
    _request_params,
    _token_count,
)

logger = logging.getLogger(__name__)


@dataclass
class _Captured:
    """What the gateway answered on the latest attempt of one model call."""

    status: int = 0
    body: bytes = b""
    provider_code: str | None = None
    parsed: dict[str, Any] | None = None
    error: BaseException | None = None


_DEFAULT_PROVIDER_BASE_URLS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "zai": _DEFAULT_LLM_BASE_URL,
}


def _chat_completions_url(base_url: str | None, provider: str = "zai") -> str:
    clean_base = (base_url or "").strip().rstrip("/")
    if not clean_base:
        normalized = provider.strip().lower()
        clean_base = _DEFAULT_PROVIDER_BASE_URLS.get(normalized, "")
        if not clean_base:
            try:
                resolved = LlmSettings(provider=normalized, api_key="placeholder").base_url
            except ValueError:
                resolved = None
            clean_base = (resolved or "").rstrip("/")
    return f"{clean_base}/{ENDPOINT}" if clean_base else ENDPOINT


def _payload_from_response(response: ModelResponse, *, default_model: str) -> tuple[dict[str, Any], bytes]:
    text = "".join(part.content for part in response.parts if isinstance(part, TextPart))
    details = response.provider_details if isinstance(response.provider_details, dict) else {}
    finish_reason = str(details.get("finish_reason") or response.finish_reason or "stop")
    usage = response.usage
    prompt_tokens = usage.input_tokens
    completion_tokens = usage.output_tokens
    reasoning_tokens = (usage.details or {}).get("reasoning_tokens")
    if reasoning_tokens is None:
        reasoning_tokens = usage.output_reasoning_tokens or None
    total_tokens = int(usage.total_tokens or ((prompt_tokens or 0) + (completion_tokens or 0)))
    usage_dict: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }
    if reasoning_tokens is not None and reasoning_tokens > 0:
        usage_dict["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
    parsed: dict[str, Any] = {
        "model": str(response.model_name or default_model),
        "choices": [{"finish_reason": finish_reason, "message": {"content": text}}],
        "usage": usage_dict,
    }
    raw_body = json.dumps(parsed, ensure_ascii=False).encode("utf-8")
    return parsed, raw_body


class _TransportModel(Model):
    """Test-only ``pydantic_ai.models.Model`` routing canonical request bytes through ``transport``."""

    def __init__(
        self,
        *,
        send: Transport,
        request_url: str,
        api_key: str,
        model_name: str,
        system: str,
        wire_body: bytes,
        captured: _Captured,
    ) -> None:
        super().__init__()
        self._send = send
        self._request_url = request_url
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        self._model_name = model_name
        self._system = system
        self._wire_body = wire_body
        self._captured = captured

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def system(self) -> str:
        return self._system

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        del messages, model_settings, model_request_parameters
        captured = self._captured
        captured.status, captured.body, captured.provider_code, captured.parsed = 0, b"", None, None
        sent: Any = self._send(self._request_url, dict(self._headers), self._wire_body)
        if inspect.isawaitable(sent):
            sent = await sent
        status, raw_body = int(sent[0]), bytes(sent[1])
        captured.status = status
        captured.body = raw_body
        if status >= 400:
            provider_code = model_policy.provider_code(raw_body)
            captured.provider_code = provider_code
            try:
                parsed_err: Any = json.loads(raw_body.decode("utf-8", errors="ignore"))
            except ValueError:
                parsed_err = raw_body.decode("utf-8", errors="ignore")
            raise SdkModelHTTPError(
                status_code=status,
                model_name=self._model_name,
                body=parsed_err,
                provider_error_code=provider_code,
            )
        parsed = json.loads(raw_body.decode())
        captured.parsed = parsed
        choice = (parsed.get("choices") or [{}])[0]
        content = str((choice.get("message") or {}).get("content") or "")
        finish_reason = choice.get("finish_reason")
        usage = parsed.get("usage") or {}
        details: dict[str, int] | None = None
        if isinstance(
            (rt := _token_count((usage.get("completion_tokens_details") or {}).get("reasoning_tokens"))), int
        ):
            details = {"reasoning_tokens": rt}
        return ModelResponse(
            parts=[TextPart(content=content)],
            usage=RequestUsage(
                input_tokens=int(_token_count(usage.get("prompt_tokens")) or 0),
                output_tokens=int(_token_count(usage.get("completion_tokens")) or 0),
                details=details,
            ),
            model_name=str(parsed.get("model") or self._model_name),
            finish_reason=finish_reason if finish_reason in {"stop", "length", "content_filter", "tool_call"} else None,
            provider_details={"finish_reason": finish_reason} if finish_reason is not None else None,
        )


class _GatewayCapability(AbstractCapability[Any]):
    """Enforce per-attempt pacer admission, ``api_call_ledger`` accounting, and seat retry backoff."""

    def __init__(
        self,
        *,
        budget: model_policy.RetryBudget,
        pacer: model_policy.ModelPacer | None,
        identity: FetchKey,
        caller: str,
        request_uri: str,
        request_params: dict[str, Any],
        default_model: str,
        answer_required: bool,
        captured: _Captured,
    ) -> None:
        super().__init__()
        self._budget = budget
        self._pacer = pacer
        self._identity = identity
        self._caller = caller
        self._request_uri = request_uri
        self._request_params = request_params
        self._default_model = default_model
        self._answer_required = answer_required
        self._captured = captured

    def get_wrapper_model(self, model: Any) -> Any:
        capability = self

        class _GatewayWrapperModel(WrapperModel):
            async def request(
                self,
                messages: list[ModelMessage],
                model_settings: ModelSettings | None,
                model_request_parameters: ModelRequestParameters,
            ) -> ModelResponse:
                captured = capability._captured
                captured.status, captured.body, captured.provider_code, captured.parsed, captured.error = (
                    0,
                    b"",
                    None,
                    None,
                    None,
                )
                attempt = capability._budget.begin_attempt()
                try:
                    with ExitStack() as stack:
                        if capability._pacer is not None:
                            stack.enter_context(capability._pacer.admitted(capability._budget.remaining_seconds))
                        call = stack.enter_context(
                            record_call(
                                SOURCE,
                                ENDPOINT,
                                identity=capability._identity,
                                caller=capability._caller,
                                request_uri=capability._request_uri,
                                cost=0,
                                admit=False,
                            )
                        )
                        call.attempt = attempt
                        call.request_params = capability._request_params
                        try:
                            response = await super().request(messages, model_settings, model_request_parameters)
                        except SdkModelHTTPError as exc:
                            status = int(exc.status_code)
                            had_transport_body = captured.status == status and bool(captured.body)
                            provider_code = (
                                exc.provider_error_code
                                or getattr(exc, "provider_error_type", None)
                                or captured.provider_code
                            )
                            captured.status = status
                            captured.provider_code = provider_code
                            captured.parsed = None
                            if had_transport_body:
                                call.observe(status_code=status, body=captured.body)
                            else:
                                resp_sha = getattr(exc, "response_sha256", None)
                                resp_len = getattr(exc, "response_byte_length", None)
                                if isinstance(resp_sha, str) and resp_sha:
                                    captured.body = b""
                                    call.observe(status_code=status)
                                    call.payload_sha256 = resp_sha
                                    if isinstance(resp_len, int) and not isinstance(resp_len, bool):
                                        call.byte_length = resp_len
                                else:
                                    raw_exc_body = getattr(exc, "body", None)
                                    if isinstance(raw_exc_body, bytes):
                                        fallback_body: bytes | None = raw_exc_body
                                    elif isinstance(raw_exc_body, str):
                                        fallback_body = raw_exc_body.encode("utf-8")
                                    elif isinstance(raw_exc_body, (dict, list)):
                                        fallback_body = json.dumps(raw_exc_body, ensure_ascii=False).encode("utf-8")
                                    else:
                                        fallback_body = None
                                    captured.body = fallback_body or b""
                                    call.observe(status_code=status, body=fallback_body)
                                    if provider_code is None and fallback_body:
                                        provider_code = model_policy.provider_code(fallback_body)
                                        captured.provider_code = provider_code
                            call.provider_code = provider_code
                            call.fail(llm.redacted_http_error(status, provider_code))
                            raise
                        except BaseException:
                            if captured.status > 0:
                                call.observe(status_code=captured.status, body=captured.body)
                            raise

                        if captured.parsed is not None and captured.body:
                            parsed, raw_body = captured.parsed, captured.body
                        else:
                            parsed, raw_body = _payload_from_response(response, default_model=capability._default_model)
                            captured.status = 200
                            captured.body = raw_body
                            captured.parsed = parsed

                        call.observe(status_code=captured.status or 200, body=raw_body)
                        usage = parsed.get("usage") or {}
                        call.cost = Decimal(int(usage.get("total_tokens") or 0))
                        call.completion_tokens = _token_count(usage.get("completion_tokens"))
                        call.reasoning_tokens = _token_count(
                            (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
                        )
                        if capability._answer_required and _cut_off(parsed):
                            call.fail(f"finish_reason={FINISH_REASON_CUT_OFF}: the answer was cut at max_tokens")
                        return response
                except BaseException as exc:
                    captured.error = exc
                    raise

        return _GatewayWrapperModel(model)

    async def on_model_request_error(self, ctx: Any, *, request_context: Any, error: Exception) -> Any:
        del ctx, request_context
        if isinstance(error, ModelConnectionError):
            wait = self._budget.wait_before_next_transport_error()
            if wait is None:
                raise error
            logger.warning(
                "model call connection error (%s) on attempt %s; waiting %.1f s",
                type(error).__name__,
                self._budget.attempts,
                wait,
            )
            await model_policy.async_sleep(wait)
            raise RetryModelRequest()
        status = self._captured.status
        if not isinstance(error, SdkModelHTTPError) or status < 400:
            raise error
        wait = self._budget.wait_before_next(status, self._captured.provider_code)
        if wait is None:
            raise error
        logger.warning(
            "model call answered HTTP %s (provider code %s) on attempt %s; waiting %.1f s",
            status,
            self._captured.provider_code,
            self._budget.attempts,
            wait,
        )
        await model_policy.async_sleep(wait)
        raise RetryModelRequest()


def _call_site(task: ModelTask) -> str:
    return "data-engine." + re.sub(r"[^a-z0-9_.-]+", "-", task.prompt_version.split(":")[0].lower())[:48]


async def _run_agent(agent: Any, user_content: str) -> None:
    async with agent:
        await agent.run(user_content, usage_limits=UsageLimits(request_limit=1))


def call_provider(
    llm_cfg: LlmSettings,
    user_content: str,
    request_body: dict[str, Any],
    decoding: DecodingSpec,
    task: ModelTask,
    caller: str,
    identity: FetchKey,
    transport: Transport | None,
) -> tuple[int, bytes, dict[str, Any], dict[str, Any], str | None]:
    """Run one model call through ``infra2_sdk.llm.create_llm_agent`` and ``AbstractCapability``."""
    budget = model_policy.RetryBudget()
    captured = _Captured()
    model_name = str(request_body["model"])
    request_uri = _chat_completions_url(llm_cfg.base_url, llm_cfg.provider)
    gateway_cap = _GatewayCapability(
        budget=budget,
        pacer=model_policy.pacer_for(gateway.capacity_environment()),
        identity=identity,
        caller=caller,
        request_uri=request_uri,
        request_params=_request_params(request_body, decoding),
        default_model=model_name,
        answer_required=task.answer_required,
        captured=captured,
    )
    agent_decoding = DecodingSpec(
        decoding_version=decoding.decoding_version,
        thinking=decoding.thinking,
        temperature=decoding.temperature,
        top_p=decoding.top_p,
        seed=decoding.seed,
        max_tokens=task.max_tokens,
        timeout=float(task.timeout_seconds),
    )
    extra_model_settings: dict[str, Any] | None = (
        {"extra_body": {"response_format": {"type": "json_object"}}} if task.wire_format == "json_object" else None
    )
    model_arg: Any = (
        _TransportModel(
            send=transport,
            request_url=request_uri,
            api_key=llm_cfg.api_key,
            model_name=model_name,
            system=llm_cfg.provider,
            wire_body=_request_bytes(request_body),
            captured=captured,
        )
        if transport is not None
        else model_name
    )
    agent = create_llm_agent(
        _call_site(task),
        settings=llm_cfg,
        model=model_arg,
        decoding=agent_decoding,
        instructions=task.instructions,
        model_settings=extra_model_settings,
        max_attempts=1,
        retries=0,
        capabilities=[gateway_cap],
    )
    ctx_fields = {
        k: v
        for k, v in {
            "infra.llm.domain_run_id": gateway.current_run_key(),
            "infra.llm.prompt_sha256": task.prompt_sha256,
        }.items()
        if v is not None
    }
    with bind_log_context(**ctx_fields):
        try:
            asyncio.run(_run_agent(agent, user_content))
        except Exception as failure:
            return _after_failed_run(captured, failure)
    return _answered(captured)


def _answered(captured: _Captured) -> tuple[int, bytes, dict[str, Any], dict[str, Any], str | None]:
    if captured.status >= 400:
        return captured.status, captured.body, {}, {}, captured.provider_code
    payload = dict(captured.parsed or {})
    return captured.status, captured.body, payload, payload.get("usage") or {}, None


def _after_failed_run(
    captured: _Captured, failure: Exception
) -> tuple[int, bytes, dict[str, Any], dict[str, Any], str | None]:
    """Map an agent failure back to the gateway answer, as the pre-SDK path did."""
    error = captured.error
    if isinstance(error, gateway.CapacityExceeded):
        if captured.status == 0:
            raise ModelCapacityRefused(error.reason, transient=error.transient) from error
        return _answered(captured)
    if isinstance(error, OSError | httpx.HTTPError | httpx2.HTTPError | ModelConnectionError):
        raise llm.ModelHTTPError(0, f"{SOURCE}: no answer: {type(error).__name__}") from error
    if error is not None and not isinstance(error, SdkModelHTTPError):
        raise error
    if captured.status >= 400 or captured.parsed is not None:
        return _answered(captured)
    if error is not None:
        raise error
    raise failure
