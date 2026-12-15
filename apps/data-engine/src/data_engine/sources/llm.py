"""Gated LLM extraction, classification, and card source (#70, #735, init.md §9)."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import urlparse

from factors.shared import extraction as extraction_primitive
from infra2_sdk.llm import DecodingSpec, LlmSettings
from truealpha_contracts.common import canonical_sha256
from truealpha_runtime.research_cards import (
    XHS_CARD_INSTRUCTIONS,
    XHS_CARD_PROMPT_VERSION,
    ResearchCard,
    build_card_prompt,
    extract_html_document,
    verify_card_html,
)

from data_engine.config import settings
from data_engine.datahub.fetch_key import FetchKey
from data_engine.sources import gateway, model_decoding, model_policy

logger = logging.getLogger(__name__)

SOURCE = model_policy.seat_contract().seat
ENDPOINT = "chat.completions"
PROMPT_VERSION = "headcount-select:v2"
MAX_CONTEXT_TOKENS = 1_000_000
FINISH_REASON_CUT_OFF = "length"
_CHARS_PER_TOKEN_FLOOR = 2.5
_COMPACT_REQUEST_BYTE_THRESHOLD = 16_384

INSTRUCTIONS = (
    "You select the company-wide total employee headcount from candidate sentences taken "
    "from an issuer's annual filing. Rules: choose exactly one candidate whose figure states "
    "the total workforce of the whole issuer as of the filing's stated date. Counts for a "
    "department, segment, subsidiary, region, or for part-time, temporary or contractor "
    "workers are NOT the total. A holding company's 'no employees' statement is not the total "
    "when a subsidiaries-wide figure exists. If no candidate states the company-wide total, "
    "answer null. Respond ONLY with a JSON object of exactly this shape: "
    '{"value": <the chosen candidate\'s integer, or null>, "candidate_index": <its [index], or null>, '
    '"reason": <one short sentence>}'
)
RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "value": {"type": ["integer", "null"]},
        "candidate_index": {"type": ["integer", "null"]},
        "reason": {"type": "string"},
    },
    "required": ["value", "candidate_index", "reason"],
}


@dataclass(frozen=True)
class ModelTask:
    prompt_version: str
    instructions: str
    response_schema: dict[str, Any]
    max_tokens: int = 300
    timeout_seconds: int = 60
    max_context_tokens: int = MAX_CONTEXT_TOKENS
    answer_required: bool = True
    wire_format: Literal["json_object", "text"] = "json_object"

    @property
    def prompt_sha256(self) -> str:
        return hashlib.sha256((self.prompt_version + "\n" + self.instructions).encode()).hexdigest()

    @property
    def schema_sha256(self) -> str:
        return canonical_sha256(self.response_schema)


HEADCOUNT_TASK = ModelTask(prompt_version=PROMPT_VERSION, instructions=INSTRUCTIONS, response_schema=RESPONSE_SCHEMA)
PROMPT_SHA256 = HEADCOUNT_TASK.prompt_sha256
SCHEMA_SHA256 = HEADCOUNT_TASK.schema_sha256


@dataclass(frozen=True)
class ModelInvocation:
    decision: dict[str, Any]
    model: str
    provider: str
    prompt_sha256: str
    request_sha256: str
    response_sha256: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    invocation_id: str
    replayed: bool
    served_model: str | None = None

    @property
    def extractor(self) -> str:
        return f"model:{self.served_model or self.model}:{self.prompt_sha256[:12]}"


Transport = Callable[[str, dict[str, str], bytes], tuple[int, bytes]]


class ModelNotConfigured(RuntimeError):
    pass


_SAFE_PROVIDER_CODE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def redacted_http_error(status: int, provider_code: str | None = None) -> str:
    """Format an HTTP failure without raw provider response text."""
    if provider_code is None:
        return f"HTTP {status}: ModelHTTPError (http={status})"
    safe_code = provider_code if _SAFE_PROVIDER_CODE_RE.fullmatch(provider_code) else "redacted"
    return f"HTTP {status}: ModelHTTPError (http={status}, provider_code={safe_code})"


class ModelHTTPError(RuntimeError):
    def __init__(self, status_code: int, message: str, provider_code: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.provider_code = provider_code

    @property
    def no_answer(self) -> bool:
        """No answer this time; the next run can get one: no reply (status 0), a failure on the
        provider's side (5xx), or an answer that the seat's retry policy calls transient (a 429 or
        a rate-limit code, but never a terminal provider code such as an account in arrears).

        Any other refusal (4xx) or a cut-off answer repeats on each run, so it is not a missing answer
        (#1816). Every lane refuses the item of a missing answer for this run and goes on (#1851).
        """
        if self.status_code == 0 or self.status_code >= 500:
            return True
        return model_policy.RetryPolicy(model_policy.retry_spec()).is_transient(self.status_code, self.provider_code)


class ModelCapacityRefused(ModelHTTPError):
    """The gateway gave no call slot. `transient` comes from the gateway's refusal: a slot or a daily
    budget frees later; an undeclared source or a share below one call repeats until configured."""

    def __init__(self, detail: str, *, transient: bool = True) -> None:
        super().__init__(429, f"{SOURCE}: {detail}")
        self.transient = transient

    @property
    def no_answer(self) -> bool:
        return self.transient


class ModelOutputTruncated(ModelHTTPError):
    def __init__(self, max_tokens: int) -> None:
        super().__init__(200, f"{SOURCE}: the answer was cut off at max_tokens {max_tokens}")
        self.max_tokens = max_tokens


class ModelContextLimitError(ModelHTTPError):
    def __init__(
        self,
        *,
        cik: int,
        accession: str,
        estimated_tokens: int,
        max_context_tokens: int,
        detail: str,
        status_code: int = 413,
    ) -> None:
        super().__init__(status_code, detail)
        self.cik = cik
        self.accession = accession
        self.estimated_tokens = estimated_tokens
        self.max_context_tokens = max_context_tokens


@dataclass(frozen=True)
class Candidate:
    value: int
    sentence: str


@dataclass(frozen=True)
class ModelSelection:
    value: int | None
    candidate_index: int | None
    reason: str
    model: str
    provider: str
    prompt_sha256: str
    request_sha256: str
    response_sha256: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    invocation_id: str
    replayed: bool
    served_model: str | None = None

    @property
    def extractor(self) -> str:
        return f"model:{self.served_model or self.model}:{self.prompt_sha256[:12]}"


def is_configured() -> bool:
    return bool(settings.llm_api_key)


def strong_model() -> str:
    """Return escalated reasoning model name, falling back to `llm_small_model`."""
    return settings.llm_large_model.strip() or settings.llm_small_model


_WS_NORM_RE = re.compile(r"\s+")


def _quote_is_anchored(quote: str, text: str) -> bool:
    norm_quote = _WS_NORM_RE.sub(" ", quote).strip().lower()
    return bool(norm_quote) and norm_quote in _WS_NORM_RE.sub(" ", text).strip().lower()


def _extract_anchor_windows(
    text: str,
    pattern: re.Pattern[str],
    *,
    before: int = 1_200,
    after: int = 2_400,
    max_chars: int = 48_000,
) -> str:
    if len(text) <= max_chars:
        return text
    spans: list[tuple[int, int]] = []
    used = 0
    for match in pattern.finditer(text):
        start = max(0, match.start() - before)
        end = min(len(text), match.end() + after)
        if spans and start <= spans[-1][1]:
            prev_s, prev_e = spans[-1]
            added = max(0, end - prev_e)
            if used + added <= max_chars:
                spans[-1] = (prev_s, max(prev_e, end))
                used += added
            continue
        if used + (end - start) > max_chars:
            break
        spans.append((start, end))
        used += end - start
    if not spans:
        return text[:max_chars]
    return "\n...\n".join(text[s:e] for s, e in spans)


def build_chat_request(
    task: ModelTask,
    user_content: str,
    *,
    model: str,
    decoding: DecodingSpec | None = None,
) -> dict[str, Any]:
    """Build canonical chat request payload for replay key hashing."""
    version = decoding or model_decoding.for_environment(gateway.capacity_environment())
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "system", "content": task.instructions}, {"role": "user", "content": user_content}],
        "max_tokens": task.max_tokens,
        "temperature": 0,
        **model_decoding.canonical_replay_parameters(version),
    }
    if task.wire_format == "json_object":
        payload["response_format"] = {"type": "json_object"}
    return payload


def _headcount_user_content(issuer_label: str, form: str, candidates: Sequence[Candidate]) -> str:
    lines = [f"[{i}] {c.value:,}: {c.sentence}" for i, c in enumerate(candidates)]
    return f"Issuer: {issuer_label}, form {form}.\nCandidates:\n" + "\n".join(lines)


def _request_params(request_body: dict[str, Any], decoding: DecodingSpec) -> dict[str, Any]:
    thinking, response_format = request_body.get("thinking"), request_body.get("response_format")
    return {
        "model": request_body.get("model"),
        "decoding_version": decoding.decoding_version,
        "thinking": thinking.get("type") if isinstance(thinking, dict) else None,
        "reasoning_effort": request_body.get("reasoning_effort"),
        "max_tokens": request_body.get("max_tokens"),
        "temperature": request_body.get("temperature"),
        "response_format": response_format.get("type") if isinstance(response_format, dict) else None,
    }


def _model_key(
    standard: str, cik: int | None, subject_key: str | None, accession: str, request_sha256: str
) -> FetchKey:
    if cik is not None and cik > 0:
        target = f"filing:{cik:010d}:{accession}" if accession else f"seat:{SOURCE}"
    elif subject_key:
        target = f"subject:{subject_key}:{accession}" if accession else f"subject:{subject_key}"
    else:
        target = f"seat:{SOURCE}"
    digest = request_sha256 if accession else f"{gateway.utc_day()}:{request_sha256}"
    return FetchKey(SOURCE, f"{ENDPOINT}?standard={standard}", target, digest)


def _stored_request(request_body: dict[str, Any]) -> dict[str, Any]:
    messages = request_body.get("messages")
    if not isinstance(messages, list):
        return request_body
    compacted: list[dict[str, Any]] = []
    changed = False
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "user" and isinstance(content := msg.get("content"), str):
            raw_bytes = content.encode("utf-8")
            if len(raw_bytes) > _COMPACT_REQUEST_BYTE_THRESHOLD:
                changed = True
                compacted.append(
                    {
                        "role": "user",
                        "content_sha256": hashlib.sha256(raw_bytes).hexdigest(),
                        "content_chars": len(content),
                        "content_bytes": len(raw_bytes),
                    }
                )
                continue
        compacted.append(msg)
    return {**request_body, "messages": compacted} if changed else request_body


def _question(request_body: dict[str, Any]) -> str:
    without_model = {key: value for key, value in _stored_request(request_body).items() if key != "model"}
    return json.dumps(without_model, sort_keys=True, ensure_ascii=False)


_CONTEXT_LIMIT_CODES = frozenset(
    {"context_length_exceeded", "context_window_exceeded", "tokens_limit_reached", "prompt_too_long"}
)
_CONTEXT_LIMIT_PHRASES = (
    "context_length_exceeded",
    "context window",
    "maximum context length",
    "prompt is too long",
    "tokens_limit_reached",
    "maximum input length",
    "exceeds the maximum number of tokens",
)


def _is_context_limit_response(status: int, body: bytes) -> bool:
    if status == 413:
        return True
    if status != 400:
        return False
    text = body.decode("utf-8", errors="ignore")
    parsed = _parse_json_payload(text)
    if isinstance(parsed, dict):
        nested = parsed.get("error")
        err = nested if isinstance(nested, dict) else parsed
        if str(err.get("code") or "").strip().lower() in _CONTEXT_LIMIT_CODES:
            return True
    lower = text.lower()
    return any(phrase in lower for phrase in _CONTEXT_LIMIT_PHRASES)


def _replay_sql(versions: int, *, use_subject_key: bool) -> str:
    same_digest = " or ".join(["(request_sha256 = %s and model = %s)"] * versions)
    same_question = ", ".join(["%s::jsonb"] * versions)
    subject_where = "subject_cik is null and subject_key = %s" if use_subject_key else "subject_cik = %s"
    return f"""
select invocation_id, decision, response_sha256, prompt_tokens, completion_tokens, request_sha256, provider,
       served_model, model
from staging.model_invocations
where {subject_where} and accession = %s
  and status_code is not null and status_code < 400
  and coalesce(response -> 'choices' -> 0 ->> 'finish_reason', '') <> '{FINISH_REASON_CUT_OFF}'
  and coalesce(decision ->> 'outcome', 'accepted') <> 'invalid'
  and not (standard = 'xhs_card' and coalesce(decision ->> 'html', '') = '')
  and ({same_digest}
       or (served_model = %s and (request - 'model') in ({same_question})))
order by case when decision ->> 'outcome' = 'accepted' then 0 else 1 end, id desc
limit 1
"""


_LOCK_SQL = "select pg_advisory_xact_lock(hashtextextended(%s, 0))"


def _lock_question_key(request_body: dict[str, Any]) -> str:
    """Serialize V1 and V2 requests sharing the same task and user content on one lock key."""
    without_decoding = {
        key: value
        for key, value in _stored_request(request_body).items()
        if key not in ("model", "thinking", "reasoning_effort")
    }
    return json.dumps(without_decoding, sort_keys=True, ensure_ascii=False)


def _lock_question(
    connection: Any, *, cik: int | None, subject_key: str | None = None, accession: str, question: str
) -> None:
    subject_token = subject_key if cik is None and subject_key else str(cik)
    digest = hashlib.sha256(question.encode()).hexdigest()
    connection.execute(_LOCK_SQL, (f"staging.model_invocations:{subject_token}:{accession}:{digest}",))


def _replay(
    connection: Any,
    *,
    task: ModelTask,
    cik: int | None,
    subject_key: str | None = None,
    accession: str,
    model: str,
    requests: Sequence[dict[str, Any]],
    validate_decision: Callable[[dict[str, Any]], Sequence[str]] | None = None,
) -> ModelInvocation | None:
    use_subject_key = cik is None
    if use_subject_key and not subject_key:
        raise ValueError("either positive cik or non-empty subject_key is required")
    subject_val: int | str = subject_key if use_subject_key and subject_key is not None else (cik or 0)
    params = (
        subject_val,
        accession,
        *(value for request in requests for value in (_request_sha256(request), model)),
        model,
        *(_question(request) for request in requests),
    )
    row = connection.execute(_replay_sql(len(requests), use_subject_key=use_subject_key), params).fetchone()
    if row is None:
        return None
    decision = row[1] if isinstance(row[1], dict) else json.loads(row[1])
    if decision.get("outcome") == "invalid":
        return None
    if validate_decision is not None and any(str(err).strip() for err in validate_decision(decision)):
        return None
    return ModelInvocation(
        decision=decision,
        model=row[8],
        provider=row[6],
        prompt_sha256=task.prompt_sha256,
        request_sha256=row[5],
        response_sha256=row[2],
        prompt_tokens=row[3],
        completion_tokens=row[4],
        invocation_id=row[0],
        replayed=True,
        served_model=row[7],
    )


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _invocation_scalar_summary(standard: str, decision: Mapping[str, Any]) -> tuple[str | None, bool | None]:
    has_html = bool(str(decision.get("html") or "").strip()) if standard == "xhs_card" else None
    outcome = decision.get("outcome")
    if isinstance(outcome, str) and outcome.strip():
        return outcome.strip(), has_html
    if standard == "xhs_card" and not has_html:
        return "invalid", False
    verdicts = decision.get("verdicts")
    partners = decision.get("partners")
    abstained = (
        ("value" in decision and decision.get("value") is None)
        or ("growth_pct" in decision and decision.get("growth_pct") is None)
        or (isinstance(partners, list) and len(partners) == 0)
        or (isinstance(verdicts, list) and not any(v is not None and str(v) != "null" for v in verdicts))
    )
    return ("abstained" if abstained else "ok"), has_html


def invoke(
    connection: Any | None,
    *,
    task: ModelTask,
    cik: int | None,
    accession: str,
    user_content: str,
    caller: str,
    standard: str,
    parse: Callable[[str], dict[str, Any]],
    refusal: Callable[[str], dict[str, Any]],
    persist: bool = True,
    transport: Transport | None = None,
    now: Callable[[], datetime] = _utcnow,
    subject_key: str | None = None,
    model: str | None = None,
    decoding: DecodingSpec | None = None,
    exact_decoding_replay: bool = False,
    validate_decision: Callable[[dict[str, Any]], Sequence[str]] | None = None,
) -> ModelInvocation:
    """Invoke seated model with locked replay and append-only persistence."""
    if not is_configured():
        raise ModelNotConfigured(f"{settings.llm_api_key_env} is not set; no provider seated (#70 scope 1)")
    resolved_cik = cik if cik is not None and cik > 0 else None
    resolved_key = subject_key or (accession if resolved_cik is None else None)
    resolved_model = (model or "").strip() or settings.llm_small_model
    resolved_decoding = decoding or model_decoding.for_environment(gateway.capacity_environment())
    request_body = build_chat_request(task, user_content, model=resolved_model, decoding=resolved_decoding)
    active_conn = connection if persist and connection is not None else None
    if active_conn is not None and resolved_cik is None and not resolved_key:
        raise ValueError("either positive cik or subject_key/accession must be provided when persist=True")
    tx_ctx = (
        active_conn.transaction()
        if active_conn is not None and callable(getattr(active_conn, "transaction", None))
        else nullcontext()
    )
    with tx_ctx:
        if active_conn is not None:
            known = (
                [request_body]
                if exact_decoding_replay
                else [
                    build_chat_request(task, user_content, model=resolved_model, decoding=v)
                    for v in model_decoding.KNOWN
                ]
            )
            _lock_question(
                active_conn,
                cik=resolved_cik,
                subject_key=resolved_key,
                accession=accession,
                question=_lock_question_key(request_body),
            )
            if (
                replayed := _replay(
                    active_conn,
                    task=task,
                    cik=resolved_cik,
                    subject_key=resolved_key,
                    accession=accession,
                    model=resolved_model,
                    requests=known,
                    validate_decision=validate_decision,
                )
            ) is not None:
                return replayed
        llm_cfg = LlmSettings(
            provider=settings.llm_provider,
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            small_model=resolved_model,
            large_model=settings.llm_large_model,
        )
        request_sha256 = _request_sha256(request_body)
        started_at = now()
        usage: dict[str, Any] = {}
        payload: dict[str, Any] = {}
        estimated_tokens = int((len(task.instructions) + len(user_content)) / _CHARS_PER_TOKEN_FLOOR)
        context_limit_exceeded = estimated_tokens > task.max_context_tokens
        provider_code: str | None = None
        prompt_tokens: int | None = None
        completion_tokens: int | None = None
        context_prefix = f"context_window_exceeded: cik={cik} accession={accession} standard={standard}"
        if context_limit_exceeded:
            status, prompt_tokens, completion_tokens, served_model = 413, estimated_tokens, 0, None
            limit_msg = (
                f"{context_prefix} estimated_tokens={estimated_tokens} "
                f"exceeds max_context_tokens={task.max_context_tokens} (chars={len(user_content)})"
            )
            logger.error("LLM context ceiling exceeded (>1M tokens): %s", limit_msg)
            body = json.dumps(
                {
                    "error": {
                        "code": "context_window_exceeded",
                        "message": limit_msg,
                        "estimated_tokens": estimated_tokens,
                        "max_context_tokens": task.max_context_tokens,
                    }
                }
            ).encode("utf-8")
            decision = {"outcome": "invalid", **refusal(limit_msg)}
        else:
            status, body, payload, usage, provider_code = _call_provider(
                llm_cfg,
                user_content,
                request_body,
                resolved_decoding,
                task,
                caller,
                _model_key(standard, resolved_cik, resolved_key, accession, request_sha256),
                transport,
            )
            prompt_tokens, completion_tokens = usage.get("prompt_tokens"), usage.get("completion_tokens")
            served_model = str(payload["model"]) if payload.get("model") else None
            if status >= 400:
                if _is_context_limit_response(status, body):
                    context_limit_exceeded = True
                    limit_msg = f"{context_prefix} {redacted_http_error(status, provider_code)}"
                    logger.error("LLM provider rejected prompt for exceeding context window: %s", limit_msg)
                    decision = {"outcome": "invalid", **refusal(limit_msg)}
                else:
                    decision = {"outcome": "invalid", **refusal(redacted_http_error(status, provider_code))}
            else:
                decision = _answer_decision(payload, request_body["max_tokens"], task.answer_required, parse, refusal)
                if validate_decision is not None and not (task.answer_required and _cut_off(payload)):
                    val_errors = [str(err) for err in validate_decision(decision) if str(err).strip()]
                    if val_errors:
                        decision = {**decision, "outcome": "invalid", "validation_errors": val_errors}
                if "outcome" not in decision:
                    decision = {
                        **decision,
                        "outcome": "invalid" if (task.answer_required and _cut_off(payload)) else "accepted",
                    }
        completed_at = now()
        response_sha256 = hashlib.sha256(body).hexdigest()
        invocation_id = "model-invocation:" + canonical_sha256(
            {
                "provider": llm_cfg.provider,
                "model": resolved_model,
                "prompt_sha256": task.prompt_sha256,
                "request_sha256": request_sha256,
                "response_sha256": response_sha256,
                "started_at": started_at.isoformat(),
                **({"served_model": served_model} if served_model else {}),
            }
        )
        invocation = ModelInvocation(
            decision,
            resolved_model,
            llm_cfg.provider,
            task.prompt_sha256,
            request_sha256,
            response_sha256,
            prompt_tokens,
            completion_tokens,
            invocation_id,
            False,
            served_model,
        )
        if active_conn is not None:
            decision_outcome, has_html = _invocation_scalar_summary(standard, invocation.decision)
            active_conn.execute(
                "insert into staging.model_invocations (invocation_id, provider, model, base_url_host, standard, subject_cik, "
                "subject_key, accession, prompt_version, prompt_sha256, schema_sha256, request_sha256, response_sha256, status_code, "
                "prompt_tokens, completion_tokens, cost, decision, request, response, started_at, completed_at, served_model, "
                "decision_outcome, has_html) "
                "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s, %s, %s, %s) "
                "on conflict (invocation_id) do nothing",
                (
                    invocation.invocation_id,
                    llm_cfg.provider,
                    invocation.model,
                    urlparse(llm_cfg.base_url or "").hostname or "",
                    standard,
                    resolved_cik,
                    resolved_key,
                    accession,
                    task.prompt_version,
                    task.prompt_sha256,
                    task.schema_sha256,
                    invocation.request_sha256,
                    invocation.response_sha256,
                    status,
                    invocation.prompt_tokens,
                    invocation.completion_tokens,
                    Decimal(int(usage.get("total_tokens") or 0)),
                    json.dumps(invocation.decision, sort_keys=True),
                    json.dumps(_stored_request(request_body), sort_keys=True, ensure_ascii=False),
                    _jsonb_or_null(body),
                    started_at,
                    completed_at,
                    invocation.served_model,
                    decision_outcome,
                    has_html,
                ),
            )
    if context_limit_exceeded:
        raise ModelContextLimitError(
            cik=resolved_cik or 0,
            accession=accession,
            estimated_tokens=estimated_tokens,
            max_context_tokens=task.max_context_tokens,
            detail=f"{SOURCE}: context_window_exceeded (subject={resolved_cik or resolved_key}, accession={accession}, estimated_tokens={estimated_tokens})",
            status_code=status,
        )
    if status >= 400:
        raise ModelHTTPError(status, f"{SOURCE}: {redacted_http_error(status, provider_code)}", provider_code)
    if task.answer_required and _cut_off(payload):
        raise ModelOutputTruncated(request_body["max_tokens"])
    return invocation


def _request_sha256(request_body: dict[str, Any]) -> str:
    return hashlib.sha256(_request_bytes(request_body)).hexdigest()


def _request_bytes(request_body: dict[str, Any]) -> bytes:
    return json.dumps(request_body, sort_keys=True, ensure_ascii=False).encode()


def _call_provider(
    llm_cfg: LlmSettings,
    user_content: str,
    request_body: dict[str, Any],
    decoding: DecodingSpec,
    task: ModelTask,
    caller: str,
    identity: FetchKey,
    transport: Transport | None,
) -> tuple[int, bytes, dict[str, Any], dict[str, Any], str | None]:
    """Run one model call through the SDK agent (imported here: it loads openai and pydantic_ai)."""
    from data_engine.sources import llm_agent

    return llm_agent.call_provider(llm_cfg, user_content, request_body, decoding, task, caller, identity, transport)


def _cut_off(payload: dict[str, Any]) -> bool:
    return ((payload.get("choices") or [{}])[0]).get("finish_reason") == FINISH_REASON_CUT_OFF


def _answer_decision(
    payload: dict[str, Any],
    max_tokens: int,
    answer_required: bool,
    parse: Callable[[str], dict[str, Any]],
    refusal: Callable[[str], dict[str, Any]],
) -> dict[str, Any]:
    if answer_required and _cut_off(payload):
        return refusal(f"truncated: finish_reason={FINISH_REASON_CUT_OFF} at max_tokens {max_tokens}")
    return parse(((payload.get("choices") or [{}])[0].get("message") or {}).get("content") or "")


def _token_count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def select_headcount(
    connection: Any | None,
    *,
    cik: int,
    accession: str,
    form: str,
    issuer_label: str,
    candidates: Sequence[Candidate],
    caller: str,
    standard: str = "employees_total",
    persist: bool = True,
    transport: Transport | None = None,
    now: Callable[[], datetime] = _utcnow,
    model: str | None = None,
    decoding: DecodingSpec | None = None,
    exact_decoding_replay: bool = False,
) -> ModelSelection:
    """Select company-wide headcount from enumerated candidates."""
    inv = invoke(
        connection,
        task=HEADCOUNT_TASK,
        cik=cik,
        accession=accession,
        user_content=_headcount_user_content(issuer_label, form, candidates),
        caller=caller,
        standard=standard,
        parse=lambda c: _parse_decision(c, candidates),
        refusal=lambda d: {"value": None, "candidate_index": None, "reason": d},
        persist=persist,
        transport=transport,
        now=now,
        model=model,
        decoding=decoding,
        exact_decoding_replay=exact_decoding_replay,
    )
    decision = inv.decision
    meta = {k: getattr(inv, k) for k in ModelInvocation.__dataclass_fields__ if k != "decision"}
    return ModelSelection(
        value=decision.get("value"),
        candidate_index=decision.get("candidate_index"),
        reason=str(decision.get("reason", "")),
        **meta,
    )


SEGMENT_THEME_PROMPT_VERSION = "segment-theme:v2"
SEGMENT_THEME_INSTRUCTIONS = (
    "You judge whether each of an issuer's reportable segments belongs to a stated investment "
    "theme. You are given the issuer's ticker and id, the theme, the definition of what counts "
    "as in-theme, and the segments as the issuer's own filing names and describes them. Judge "
    "that issuer and no other: never substitute a different company for it. Judge each segment "
    "on the theme definition alone. Answer true when the segment's revenue is predominantly in "
    "the theme, false when it predominantly is not, and null when the segment's name and "
    "description do not carry enough information to decide — null is a correct answer and is "
    "preferred over a guess. Return one verdict per segment, using the [index] given. Respond "
    'ONLY with a JSON object of exactly this shape: {"verdicts": [{"index": <int>, '
    '"in_theme": <true|false|null>, "reason": <one short sentence>}]}'
)
SEGMENT_THEME_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "in_theme": {"type": ["boolean", "null"]},
                    "reason": {"type": "string"},
                },
                "required": ["index", "in_theme", "reason"],
            },
        }
    },
    "required": ["verdicts"],
}
SEGMENT_THEME_TASK = ModelTask(
    prompt_version=SEGMENT_THEME_PROMPT_VERSION,
    instructions=SEGMENT_THEME_INSTRUCTIONS,
    response_schema=SEGMENT_THEME_SCHEMA,
    max_tokens=900,
)


@dataclass(frozen=True)
class ThemeClassification:
    """Per-segment theme classification verdicts (`True`, `False`, or `None`)."""

    verdicts: tuple[bool | None, ...]
    reasons: tuple[str, ...]
    invocation: ModelInvocation

    @property
    def extractor(self) -> str:
        return self.invocation.extractor


_JSON_FENCE_RE = re.compile(r"\A```(?:json)?\s*(.*?)\s*```\Z", re.IGNORECASE | re.DOTALL)


def _parse_json_payload(content: str) -> Any:
    cleaned = content.strip()
    if match := _JSON_FENCE_RE.match(cleaned):
        cleaned = match.group(1).strip()
    try:
        return json.loads(cleaned)
    except (json.JSONDecodeError, ValueError):
        return None


def _json_list_field(content: str, key: str) -> list[Any] | None:
    parsed = _parse_json_payload(content)
    if parsed is None:
        return None
    objects = parsed if isinstance(parsed, list) else [parsed]
    if not all(isinstance(entry, dict) for entry in objects):
        return None
    return [item for entry in objects if isinstance(found := entry.get(key), list) for item in found]


def _parse_theme_verdicts(content: str, segments: Sequence[str]) -> dict[str, Any]:
    verdicts: list[bool | None] = [None] * len(segments)
    reasons: list[str] = [""] * len(segments)
    items = _json_list_field(content, "verdicts")
    if items is None:
        return {
            "verdicts": verdicts,
            "reasons": [f"unparseable model answer: {content[:120]!r}"] * len(segments),
            "outcome": "invalid",
        }
    for item in items:
        if not isinstance(item, dict):
            continue
        index = item.get("index")
        if not isinstance(index, int) or not 0 <= index < len(segments):
            continue
        value = item.get("in_theme")
        verdicts[index] = value if isinstance(value, bool) else None
        reasons[index] = str(item.get("reason", ""))[:400]
    outcome = "accepted" if any(v is not None for v in verdicts) else "abstained"
    return {"verdicts": verdicts, "reasons": reasons, "outcome": outcome}


def classify_segments(
    connection: Any | None,
    *,
    cik: int,
    accession: str,
    issuer_label: str,
    theme: str,
    inclusion: str,
    segments: Sequence[str],
    caller: str,
    standard: str = "segment_revenue",
    persist: bool = True,
    transport: Transport | None = None,
    now: Callable[[], datetime] = _utcnow,
) -> ThemeClassification:
    """Classify reportable segment names against an investment theme."""
    lines = "\n".join(f"[{i}] {name}" for i, name in enumerate(segments))
    user = f"Issuer: {issuer_label}.\nTheme: {theme}.\nIn-theme means: {inclusion}\nSegments:\n{lines}"
    inv = invoke(
        connection,
        task=SEGMENT_THEME_TASK,
        cik=cik,
        accession=accession,
        user_content=user,
        caller=caller,
        standard=standard,
        parse=lambda c: _parse_theme_verdicts(c, segments),
        refusal=lambda d: {"verdicts": [None] * len(segments), "reasons": [d] * len(segments)},
        persist=persist,
        transport=transport,
        now=now,
    )
    raw_v, raw_r = inv.decision.get("verdicts") or [], inv.decision.get("reasons") or []
    verdicts = tuple(
        (raw_v[i] if i < len(raw_v) and isinstance(raw_v[i], bool) else None) for i in range(len(segments))
    )
    reasons = tuple(str(raw_r[i]) if i < len(raw_r) else "" for i in range(len(segments)))
    return ThemeClassification(verdicts=verdicts, reasons=reasons, invocation=inv)


def _jsonb_or_null(body: bytes) -> str | None:
    try:
        return json.dumps(json.loads(body.decode()), ensure_ascii=False)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _parse_decision(content: str, candidates: Sequence[Candidate]) -> dict[str, Any]:
    def _null(reason: str, *, outcome: str) -> dict[str, Any]:
        return {"value": None, "candidate_index": None, "reason": reason, "outcome": outcome}

    parsed = _parse_json_payload(content)
    if not isinstance(parsed, dict):
        return _null(f"unparseable model answer: {content[:120]!r}", outcome="invalid")
    value, index = parsed.get("value"), parsed.get("candidate_index")
    reason = str(parsed.get("reason", ""))[:400]
    if value is None:
        return _null(reason or "model answered null", outcome="abstained")
    try:
        value = int(value)
    except (TypeError, ValueError):
        return _null(f"non-integer model value {value!r}", outcome="invalid")
    matching = [i for i, c in enumerate(candidates) if c.value == value]
    if not matching:
        return _null(f"model chose {value}, which is not a candidate", outcome="invalid")
    chosen = index if isinstance(index, int) and index in matching else matching[0]
    return {"value": value, "candidate_index": chosen, "reason": reason, "outcome": "accepted"}


def as_selection(selection: ModelSelection) -> extraction_primitive.Selection | None:
    if selection.value is None or selection.candidate_index is None:
        return None
    return extraction_primitive.Selection(
        value=selection.value,
        candidate_index=selection.candidate_index,
        extractor=selection.extractor,
        reason=selection.reason,
        invocation_id=selection.invocation_id,
    )


def _integral_value(value: int | float) -> int:
    if isinstance(value, int):
        return value
    if value.is_integer():
        return int(value)
    raise ValueError(f"as_selector() received a non-integral candidate value {value!r}; headcount candidates are int")


def as_selector(
    connection: Any | None,
    *,
    cik: int,
    accession: str,
    form: str,
    issuer_label: str,
    caller: str,
    standard: str = "employees_total",
    persist: bool = True,
    transport: Transport | None = None,
    now: Callable[[], datetime] = _utcnow,
    on_model_selection: Callable[[ModelSelection], None] | None = None,
    model: str | None = None,
    decoding: DecodingSpec | None = None,
    exact_decoding_replay: bool = False,
) -> extraction_primitive.Selector:
    """Bind replay context into a `Selector` callable."""

    def select(candidates: Sequence[extraction_primitive.Candidate]) -> extraction_primitive.Selection | None:
        local_candidates = [Candidate(value=_integral_value(c.value), sentence=c.sentence) for c in candidates]
        selection = select_headcount(
            connection,
            cik=cik,
            accession=accession,
            form=form,
            issuer_label=issuer_label,
            candidates=local_candidates,
            caller=caller,
            standard=standard,
            persist=persist,
            transport=transport,
            now=now,
            model=model,
            decoding=decoding,
            exact_decoding_replay=exact_decoding_replay,
        )
        if on_model_selection is not None:
            on_model_selection(selection)
        return as_selection(selection)

    return select


SUPPLY_CHAIN_PROMPT_VERSION = "supply-chain-extract:v1"
SUPPLY_CHAIN_INSTRUCTIONS = (
    "You extract explicitly named external supply-chain partner organizations (suppliers and "
    "customers) from an issuer's annual SEC 10-K filing text. Rules: "
    "1. Extract ONLY specific, named third-party companies or corporate groups (e.g., 'Taiwan "
    "Semiconductor Manufacturing Company Limited', 'SK Hynix Inc.', 'McKesson Corporation'). "
    "2. Never extract generic groups ('third parties', 'various suppliers', 'cloud providers', "
    "'retail customers', 'government agencies'), internal segments, subsidiaries of the issuer, "
    "auditors, or executive biographies. "
    "3. Set relation_type to 'supplier' when the partner manufactures, fabricates, supplies "
    "components/materials/foundry services to, or is a subcontractor for the issuer. "
    "4. Set relation_type to 'customer' when the partner buys from, distributes for, or accounts "
    "for revenue of the issuer. "
    "5. Provide the canonical corporate name in partner_name, optional ticker if known or null, "
    "optional revenue_share_pct (0 to 100 numeric) if explicitly stated or null, and a verbatim "
    "evidence_quote (<=240 chars) from the filing text. Deduplicate partners by canonical company "
    "and relation_type. "
    'Respond ONLY with a JSON object of this shape: {"partners": [{"partner_name": <str>, '
    '"ticker": <str|null>, "relation_type": <"supplier"|"customer">, '
    '"revenue_share_pct": <number|null>, "evidence_quote": <str>}]}'
)
SUPPLY_CHAIN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "partners": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "partner_name": {"type": "string"},
                    "ticker": {"type": ["string", "null"]},
                    "relation_type": {"type": "string", "enum": ["supplier", "customer"]},
                    "revenue_share_pct": {"type": ["number", "null"]},
                    "evidence_quote": {"type": "string"},
                },
                "required": ["partner_name", "relation_type", "evidence_quote"],
            },
        }
    },
    "required": ["partners"],
}
SUPPLY_CHAIN_TASK = ModelTask(
    prompt_version=SUPPLY_CHAIN_PROMPT_VERSION,
    instructions=SUPPLY_CHAIN_INSTRUCTIONS,
    response_schema=SUPPLY_CHAIN_SCHEMA,
    max_tokens=2400,
    timeout_seconds=180,
    max_context_tokens=MAX_CONTEXT_TOKENS,
)


@dataclass(frozen=True)
class ExtractedSupplyChainPartner:
    partner_name: str
    ticker: str | None
    relation_type: str
    revenue_share_pct: Decimal | None
    evidence_quote: str


@dataclass(frozen=True)
class SupplyChainExtraction:
    partners: tuple[ExtractedSupplyChainPartner, ...]
    invocation: ModelInvocation

    @property
    def extractor(self) -> str:
        return self.invocation.extractor


def _as_partner(item: Any) -> ExtractedSupplyChainPartner | None:
    if not isinstance(item, dict):
        return None
    name = str(item.get("partner_name") or "").strip()
    rel = str(item.get("relation_type") or "").strip().lower()
    quote = str(item.get("evidence_quote") or "").strip()[:240]
    if not name or rel not in ("supplier", "customer") or not quote:
        return None
    raw_ticker = item.get("ticker")
    ticker = str(raw_ticker).strip().upper() if isinstance(raw_ticker, str) and raw_ticker.strip() else None
    raw_share = item.get("revenue_share_pct")
    share: Decimal | None = None
    if isinstance(raw_share, int | float | str) and not isinstance(raw_share, bool):
        try:
            val = Decimal(str(raw_share))
            if Decimal("0") <= val <= Decimal("100"):
                share = val
        except Exception:  # noqa: BLE001
            share = None
    return ExtractedSupplyChainPartner(name, ticker, rel, share, quote)


def _parse_supply_chain_partners(content: str) -> dict[str, Any]:
    items = _json_list_field(content, "partners")
    if items is None:
        return {"partners": [], "reason": f"unparseable model answer: {content[:120]!r}", "outcome": "invalid"}
    partners: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        if (partner := _as_partner(item)) is None:
            continue
        key = (partner.relation_type, partner.partner_name.lower())
        if key not in seen:
            seen.add(key)
            row = asdict(partner)
            row["revenue_share_pct"] = None if partner.revenue_share_pct is None else str(partner.revenue_share_pct)
            partners.append(row)
    return {"partners": partners, "reason": "ok", "outcome": "accepted" if partners else "abstained"}


_SUPPLY_CHAIN_MAX_FILING_CHARS = 360_000
_SUPPLY_CHAIN_ANCHOR_RE = re.compile(
    r"supply[\s-]*chain|customer|supplier|vendor|concentration|segment|reliance|"
    r"significant\s+customer|sole\s+supplier|contract\s+manufacturer|10%|note\s+\d+|item\s+1a?\b",
    re.IGNORECASE,
)


def _merge_anchor_spans(text: str, start_bound: int, end_bound: int, budget: int) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    used = 0
    for match in _SUPPLY_CHAIN_ANCHOR_RE.finditer(text, start_bound, end_bound):
        win_start = max(start_bound, match.start() - 3_000)
        win_end = min(end_bound, match.end() + 5_000)
        if spans and win_start <= spans[-1][1]:
            prev_s, prev_e = spans[-1]
            added = max(0, win_end - prev_e)
            if used + added <= budget:
                spans[-1] = (prev_s, max(prev_e, win_end))
                used += added
            continue
        if used + (win_end - win_start) > budget:
            break
        spans.append((win_start, win_end))
        used += win_end - win_start
    return spans


def _bound_supply_chain_filing_text(filing_text: str) -> str:
    if len(filing_text) <= _SUPPLY_CHAIN_MAX_FILING_CHARS:
        return filing_text
    if int(len(filing_text) / _CHARS_PER_TOKEN_FLOOR) > MAX_CONTEXT_TOKENS:
        return filing_text
    head_len = _SUPPLY_CHAIN_MAX_FILING_CHARS // 3
    tail_len = _SUPPLY_CHAIN_MAX_FILING_CHARS // 6
    mid_budget = _SUPPLY_CHAIN_MAX_FILING_CHARS - head_len - tail_len - 128
    tail_start = len(filing_text) - tail_len
    spans = _merge_anchor_spans(filing_text, head_len, tail_start, mid_budget)
    parts = [filing_text[:head_len], *(filing_text[s:e] for s, e in spans), filing_text[tail_start:]]
    return "\n...\n".join(parts)


def identify_supply_chain_partners(
    connection: Any | None,
    *,
    cik: int,
    accession: str,
    issuer_label: str,
    filing_text: str,
    caller: str = "supply_chain_extraction",
    standard: str = "supply_chain",
    persist: bool = True,
    transport: Transport | None = None,
    now: Callable[[], datetime] = _utcnow,
    model: str | None = None,
    decoding: DecodingSpec | None = None,
    exact_decoding_replay: bool = False,
) -> SupplyChainExtraction:
    """Extract named third-party suppliers and customers from 10-K text."""
    bounded = _bound_supply_chain_filing_text(filing_text)
    user = f"Issuer: {issuer_label} (CIK {cik:010d}), form 10-K, accession {accession}.\nFiling text:\n{bounded}"
    inv = invoke(
        connection,
        task=SUPPLY_CHAIN_TASK,
        cik=cik,
        accession=accession,
        user_content=user,
        caller=caller,
        standard=standard,
        parse=_parse_supply_chain_partners,
        refusal=lambda d: {"partners": [], "reason": d},
        persist=persist,
        transport=transport,
        now=now,
        model=model,
        decoding=decoding,
        exact_decoding_replay=exact_decoding_replay,
    )
    partners = tuple(p for item in inv.decision.get("partners") or [] if (p := _as_partner(item)) is not None)
    return SupplyChainExtraction(partners=partners, invocation=inv)


XHS_CARD_TASK = ModelTask(
    prompt_version=XHS_CARD_PROMPT_VERSION,
    instructions=XHS_CARD_INSTRUCTIONS,
    response_schema={"type": "string"},
    max_tokens=8_192,
    timeout_seconds=120,
    wire_format="text",
)


@dataclass(frozen=True)
class XhsCardGenerationResult:
    card_id: str
    html: str
    render_mode: str
    prompt_sha256: str
    model: str | None
    invocation_id: str | None
    replayed: bool


def _parse_xhs_card_html(content: str) -> dict[str, Any]:
    parsed = _parse_json_payload(content)
    if isinstance(parsed, dict) and isinstance(parsed.get("html"), str):
        extracted_json_html = extract_html_document(parsed["html"])
        if "<html" in extracted_json_html.lower() and "</html>" in extracted_json_html.lower():
            return {"html": extracted_json_html, "reason": "ok", "outcome": "accepted"}
    extracted = extract_html_document(content)
    if "<html" in extracted.lower() and "</html>" in extracted.lower():
        return {"html": extracted, "reason": "ok", "outcome": "accepted"}
    return {"html": "", "reason": f"unparseable html output: {content[:120]!r}", "outcome": "invalid"}


def _validate_xhs_card_decision(card: ResearchCard, decision: dict[str, Any]) -> list[str]:
    candidate_html = str(decision.get("html") or "")
    if not candidate_html:
        return [str(decision.get("reason") or "empty_html")]
    ok, violations = verify_card_html(card, candidate_html)
    return [] if ok else list(violations)


def generate_xhs_card_html(
    connection: Any | None,
    *,
    card: ResearchCard,
    caller: str = "xhs_card_html",
    standard: str = "xhs_card",
    persist: bool = True,
    transport: Transport | None = None,
    now: Callable[[], datetime] = _utcnow,
) -> XhsCardGenerationResult:
    """Generate and verify 1080x1440 Xiaohongshu HTML card via the seated LLM without deterministic fallback."""
    invocation = invoke(
        connection,
        task=XHS_CARD_TASK,
        cik=None,
        subject_key=card.card_id,
        accession=card.card_id[:36],
        user_content=build_card_prompt(card),
        caller=caller,
        standard=standard,
        parse=_parse_xhs_card_html,
        refusal=lambda detail: {"html": "", "reason": detail, "outcome": "invalid"},
        persist=persist,
        transport=transport,
        now=now,
        validate_decision=lambda dec: _validate_xhs_card_decision(card, dec),
    )
    candidate_html = str(invocation.decision.get("html") or "")
    if invocation.decision.get("outcome") == "invalid":
        violations = invocation.decision.get("validation_errors") or [
            invocation.decision.get("reason") or "invalid_html"
        ]
        raise ValueError(f"xhs_card_html failed fact-preservation verifier for {card.card_id}: {violations}")
    ok, violations = verify_card_html(card, candidate_html)
    if not ok:
        raise ValueError(f"xhs_card_html failed fact-preservation verifier for {card.card_id}: {violations}")
    return XhsCardGenerationResult(
        card.card_id,
        candidate_html,
        "model_glm",
        invocation.prompt_sha256,
        invocation.served_model or invocation.model,
        invocation.invocation_id,
        invocation.replayed,
    )


HEADCOUNT_FILING_PROMPT_VERSION = "headcount-filing-extract:v1"
HEADCOUNT_FILING_INSTRUCTIONS = (
    "You extract an issuer's company-wide total employee headcount directly from SEC filing text "
    "when regex pre-extraction found no clean candidate. Rules: "
    "1. Return ONLY an explicit company-wide workforce figure stated for the whole issuer (not a segment, "
    "subsidiary, region, or part-time/contractor slice). "
    "2. Provide the exact verbatim evidence_quote (<=240 chars) from the filing containing that figure. "
    "3. If no clear company-wide figure appears, set value to null. "
    'Respond ONLY with a JSON object: {"value": <integer|null>, "as_of": <"YYYY-MM-DD"|null>, '
    '"evidence_quote": <str>, "reason": <one short sentence>}'
)
HEADCOUNT_FILING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "value": {"type": ["integer", "null"]},
        "as_of": {"type": ["string", "null"]},
        "evidence_quote": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["value", "evidence_quote", "reason"],
}
HEADCOUNT_FILING_TASK = ModelTask(
    prompt_version=HEADCOUNT_FILING_PROMPT_VERSION,
    instructions=HEADCOUNT_FILING_INSTRUCTIONS,
    response_schema=HEADCOUNT_FILING_SCHEMA,
    max_tokens=400,
    timeout_seconds=120,
)
_HEADCOUNT_EXCERPT_RE = re.compile(
    r"employees?|headcount|workforce|human\s+capital|full[- ]time|associates|team\s+members",
    re.IGNORECASE,
)
_SCALED_NUM_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*(thousand|million)", re.IGNORECASE)
_PLAIN_NUM_RE = re.compile(r"(?<![.\d])(\d{1,3}(?:,\d{3})+|\d{2,7})(?![.\d])")


@dataclass(frozen=True)
class FilingHeadcountExtraction:
    value: int | None
    as_of: str | None
    evidence_quote: str
    reason: str
    invocation: ModelInvocation

    @property
    def extractor(self) -> str:
        return self.invocation.extractor


def _quote_mentions_headcount(quote: str, expected: int) -> bool:
    for match in _PLAIN_NUM_RE.finditer(quote):
        try:
            if int(match.group(1).replace(",", "")) == expected:
                return True
        except ValueError:
            continue
    exp_dec = Decimal(expected)
    for match in _SCALED_NUM_RE.finditer(quote):
        try:
            num = Decimal(match.group(1).replace(",", ""))
        except Exception:  # noqa: BLE001
            continue
        mult = Decimal(1_000) if match.group(2).lower() == "thousand" else Decimal(1_000_000)
        if exp_dec > 0 and abs(num * mult - exp_dec) / exp_dec <= Decimal("0.005"):
            return True
    return False


def _parse_filing_headcount(content: str, filing_text: str) -> dict[str, Any]:
    def _null(reason: str, quote: str = "", *, outcome: str) -> dict[str, Any]:
        return {"value": None, "as_of": None, "evidence_quote": quote, "reason": reason, "outcome": outcome}

    parsed = _parse_json_payload(content)
    if not isinstance(parsed, dict):
        return _null(f"unparseable model answer: {content[:120]!r}", outcome="invalid")
    raw_val = parsed.get("value")
    quote = str(parsed.get("evidence_quote") or "").strip()[:240]
    reason = str(parsed.get("reason") or "")[:400]
    raw_as_of = parsed.get("as_of")
    as_of = str(raw_as_of).strip()[:32] if isinstance(raw_as_of, str) and raw_as_of.strip() else None
    if raw_val is None:
        return _null(reason or "model answered null", quote, outcome="abstained")
    if isinstance(raw_val, bool):
        return _null(f"invalid boolean value {raw_val!r}", quote, outcome="invalid")
    try:
        value = int(raw_val)
    except (TypeError, ValueError):
        return _null(f"non-integer headcount {raw_val!r}", quote, outcome="invalid")
    if not 10 <= value <= 5_000_000:
        return _null(f"headcount {value} outside plausible [10, 5_000_000]", quote, outcome="invalid")
    if not _quote_is_anchored(quote, filing_text):
        return _null("evidence_quote not anchored verbatim in filing text", quote, outcome="invalid")
    if not _quote_mentions_headcount(quote, value):
        return _null(f"headcount {value} not supported numerically by evidence_quote", quote, outcome="invalid")
    return {"value": value, "as_of": as_of, "evidence_quote": quote, "reason": reason, "outcome": "accepted"}


def extract_headcount_from_filing_text(
    connection: Any | None,
    *,
    cik: int,
    accession: str,
    form: str,
    issuer_label: str,
    filing_text: str,
    caller: str = "headcount_filing_fallback",
    standard: str = "employees_total",
    persist: bool = True,
    transport: Transport | None = None,
    now: Callable[[], datetime] = _utcnow,
    model: str | None = None,
    decoding: DecodingSpec | None = None,
    exact_decoding_replay: bool = False,
) -> FilingHeadcountExtraction:
    """Fallback full-filing headcount extraction with verbatim quote verification."""
    excerpt = _extract_anchor_windows(filing_text, _HEADCOUNT_EXCERPT_RE)
    user = f"Issuer: {issuer_label} (CIK {cik:010d}), form {form}, accession {accession}.\nExcerpts:\n{excerpt}"
    inv = invoke(
        connection,
        task=HEADCOUNT_FILING_TASK,
        cik=cik,
        accession=accession,
        user_content=user,
        caller=caller,
        standard=standard,
        parse=lambda c: _parse_filing_headcount(c, filing_text),
        refusal=lambda d: {"value": None, "as_of": None, "evidence_quote": "", "reason": d},
        persist=persist,
        transport=transport,
        now=now,
        model=model,
        decoding=decoding,
        exact_decoding_replay=exact_decoding_replay,
    )
    val = inv.decision.get("value")
    return FilingHeadcountExtraction(
        value=int(val) if isinstance(val, int) and not isinstance(val, bool) else None,
        as_of=inv.decision.get("as_of"),
        evidence_quote=str(inv.decision.get("evidence_quote") or ""),
        reason=str(inv.decision.get("reason") or ""),
        invocation=inv,
    )


COMPANY_GUIDANCE_PROMPT_VERSION = "company-guidance-extract:v2"
COMPANY_GUIDANCE_INSTRUCTIONS = (
    "You extract management's forward guidance for EPS, net income, or revenue from SEC filings "
    "(including Form 8-K Item 2.02 / EX-99.1 outlook releases and Form 10-K/20-F outlook sections). Rules: "
    "1. Prefer eps_growth or net_income_growth; use revenue_growth when earnings growth guidance is absent. "
    "2. If management states an explicit YoY growth percentage (e.g., 18.5 or range midpoint), set growth_pct. "
    "3. Otherwise, if management states a dollar revenue/income or per-share EPS outlook (single figure or range), "
    "leave growth_pct null and set guided_low, guided_high, guided_unit "
    '("usd"|"usd_million"|"usd_billion"|"per_share"), and prior_base_value if a comparable prior base is stated '
    "or provided in the prompt context. "
    "4. Provide the verbatim evidence_quote (<=240 chars) containing those numbers and forward fiscal_period. "
    "5. If no forward quantitative outlook exists, set both growth_pct and guided_low to null. "
    'Respond ONLY with JSON: {"growth_pct": <number|null>, "guided_low": <number|null>, '
    '"guided_high": <number|null>, "guided_unit": <"usd"|"usd_million"|"usd_billion"|"per_share"|"percent"|null>, '
    '"prior_base_value": <number|null>, "metric_basis": <"eps_growth"|"net_income_growth"|"revenue_growth"|null>, '
    '"fiscal_period": <str|null>, "evidence_quote": <str>, "reason": <one short sentence>}'
)
COMPANY_GUIDANCE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "growth_pct": {"type": ["number", "null"]},
        "guided_low": {"type": ["number", "null"]},
        "guided_high": {"type": ["number", "null"]},
        "guided_unit": {
            "type": ["string", "null"],
            "enum": ["usd", "usd_million", "usd_billion", "per_share", "percent", None],
        },
        "prior_base_value": {"type": ["number", "null"]},
        "metric_basis": {
            "type": ["string", "null"],
            "enum": ["eps_growth", "net_income_growth", "revenue_growth", None],
        },
        "fiscal_period": {"type": ["string", "null"]},
        "evidence_quote": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["growth_pct", "metric_basis", "evidence_quote", "reason"],
}
COMPANY_GUIDANCE_TASK = ModelTask(
    prompt_version=COMPANY_GUIDANCE_PROMPT_VERSION,
    instructions=COMPANY_GUIDANCE_INSTRUCTIONS,
    response_schema=COMPANY_GUIDANCE_SCHEMA,
    max_tokens=550,
    timeout_seconds=120,
)
_GUIDANCE_EXCERPT_RE = re.compile(
    r"outlook|guidance|expect(?:s|ed)?|forecast|anticipate|full[- ]year|fiscal\s+20\d{2}|"
    r"revenue\s+is\s+expected|diluted\s+(?:eps|earnings)|billion|million|growth",
    re.IGNORECASE,
)
_PCT_RANGE_RE = re.compile(
    r"([-+]?\d+(?:\.\d+)?)\s*%?\s*(?:to|and|-|–|—)\s*([-+]?\d+(?:\.\d+)?)\s*(?:%|percent)",
    re.IGNORECASE,
)
_PCT_SINGLE_RE = re.compile(r"([-+]?\d+(?:\.\d+)?)\s*(?:%|percent)", re.IGNORECASE)
_GUIDED_NUM_RE = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")
_FISCAL_YEAR_RE = re.compile(r"(20\d{2})")
_GUIDED_UNIT_MULTIPLIERS: dict[str, Decimal] = {
    "usd": Decimal("1"),
    "usd_million": Decimal("1000000"),
    "usd_billion": Decimal("1000000000"),
    "per_share": Decimal("1"),
}
_ALLOWED_GUIDANCE_BASES = frozenset({"eps_growth", "net_income_growth", "revenue_growth"})


@dataclass(frozen=True)
class CompanyGuidanceExtraction:
    growth_pct: Decimal | None
    metric_basis: str | None
    fiscal_period: str | None
    evidence_quote: str
    reason: str
    invocation: ModelInvocation

    @property
    def extractor(self) -> str:
        return self.invocation.extractor


def _quote_mentions_guidance_pct(quote: str, expected_pct: Decimal) -> bool:
    for match in _PCT_RANGE_RE.finditer(quote):
        try:
            lo, hi = Decimal(match.group(1)), Decimal(match.group(2))
        except Exception:  # noqa: BLE001
            continue
        low, high = min(lo, hi), max(lo, hi)
        if low - Decimal("0.25") <= expected_pct <= high + Decimal("0.25"):
            return True
    for match in _PCT_SINGLE_RE.finditer(quote):
        try:
            val = Decimal(match.group(1))
        except Exception:  # noqa: BLE001
            continue
        if abs(val - expected_pct) <= Decimal("0.5"):
            return True
    return False


def _quote_mentions_guidance_numbers(quote: str, lo: Decimal, hi: Decimal) -> bool:
    nums: list[Decimal] = []
    for m in _GUIDED_NUM_RE.finditer(quote):
        try:
            nums.append(Decimal(m.group(0).replace(",", "")))
        except Exception:  # noqa: BLE001
            continue
    return any(abs(v - lo) <= Decimal("0.05") for v in nums) and any(abs(v - hi) <= Decimal("0.05") for v in nums)


def _is_stale_fiscal_period(fiscal_period: str | None, reference_year: int | None) -> bool:
    if not fiscal_period or reference_year is None:
        return False
    m = _FISCAL_YEAR_RE.search(fiscal_period)
    if m:
        return int(m.group(1)) < reference_year - 1
    short = re.search(r"\bFY\s?(\d{2})\b", fiscal_period, re.IGNORECASE)
    if short:
        return (2000 + int(short.group(1))) < reference_year - 1
    return False


def _parse_company_guidance(
    content: str,
    filing_text: str,
    *,
    prior_baselines: dict[str, Decimal] | None = None,
    reference_year: int | None = None,
) -> dict[str, Any]:
    def _null(reason: str, quote: str = "", *, outcome: str) -> dict[str, Any]:
        return {
            "growth_pct": None,
            "metric_basis": None,
            "fiscal_period": None,
            "evidence_quote": quote,
            "reason": reason,
            "outcome": outcome,
        }

    parsed = _parse_json_payload(content)
    if not isinstance(parsed, dict):
        return _null(f"unparseable model answer: {content[:120]!r}", outcome="invalid")
    raw_growth = parsed.get("growth_pct")
    raw_low = parsed.get("guided_low")
    raw_high = parsed.get("guided_high")
    raw_unit = parsed.get("guided_unit")
    raw_prior = parsed.get("prior_base_value")
    basis = parsed.get("metric_basis")
    quote = str(parsed.get("evidence_quote") or "").strip()[:240]
    reason = str(parsed.get("reason") or "")[:400]
    raw_fp = parsed.get("fiscal_period")
    fiscal_period = str(raw_fp).strip()[:24] if isinstance(raw_fp, str) and raw_fp.strip() else None
    if raw_growth is None and raw_low is None:
        return _null(reason or "model answered null", quote, outcome="abstained")
    clean_basis = str(basis).strip().lower() if isinstance(basis, str) else ""
    if clean_basis not in _ALLOWED_GUIDANCE_BASES:
        return _null(f"invalid metric_basis {basis!r}", quote, outcome="invalid")
    if _is_stale_fiscal_period(fiscal_period, reference_year):
        return _null(f"historical fiscal_period {fiscal_period!r} predates cutoff", quote, outcome="invalid")
    if not _quote_is_anchored(quote, filing_text):
        return _null("evidence_quote not anchored verbatim in filing text", quote, outcome="invalid")

    if raw_growth is not None:
        if isinstance(raw_growth, bool):
            return _null(f"invalid boolean growth_pct {raw_growth!r}", quote, outcome="invalid")
        try:
            growth_pct = Decimal(str(raw_growth))
        except Exception:  # noqa: BLE001
            return _null(f"non-numeric growth_pct {raw_growth!r}", quote, outcome="invalid")
        if not growth_pct.is_finite() or growth_pct <= Decimal("-99") or growth_pct > Decimal("500"):
            return _null(f"growth_pct {growth_pct} outside (-99, 500]", quote, outcome="invalid")
        if not _quote_mentions_guidance_pct(quote, growth_pct):
            return _null(
                f"growth_pct {growth_pct}% not supported by percentages in evidence_quote", quote, outcome="invalid"
            )
        return {
            "growth_pct": str(growth_pct),
            "metric_basis": clean_basis,
            "fiscal_period": fiscal_period,
            "evidence_quote": quote,
            "reason": reason,
            "outcome": "accepted",
        }

    # Range / dollar / EPS outlook path -> exact Decimal implied growth against prior base.
    try:
        lo_val = Decimal(str(raw_low))
        hi_val = Decimal(str(raw_high)) if raw_high is not None else lo_val
    except Exception:  # noqa: BLE001
        return _null("non-numeric guided_low/guided_high", quote, outcome="invalid")
    if not _quote_mentions_guidance_numbers(quote, lo_val, hi_val):
        return _null("guided dollar/EPS values not verbatim in evidence_quote", quote, outcome="invalid")
    unit_key = str(raw_unit or "usd").strip().lower()
    if unit_key not in _GUIDED_UNIT_MULTIPLIERS:
        return _null(f"unsupported guided_unit {raw_unit!r}", quote, outcome="invalid")
    midpoint = ((lo_val + hi_val) / Decimal("2")) * _GUIDED_UNIT_MULTIPLIERS[unit_key]
    base_val: Decimal | None = None
    if raw_prior is not None and not isinstance(raw_prior, bool):
        try:
            prior_num = Decimal(str(raw_prior))
            if prior_num != 0 and prior_num.is_finite():
                scaled_prior = (
                    prior_num * _GUIDED_UNIT_MULTIPLIERS[unit_key]
                    if abs(prior_num) < Decimal("100000") and unit_key in ("usd_million", "usd_billion")
                    else prior_num
                )
                base_val = scaled_prior
        except Exception:  # noqa: BLE001
            base_val = None
    if base_val is None and prior_baselines:
        db_base = prior_baselines.get(clean_basis)
        if db_base is not None and db_base != 0:
            base_val = db_base
    if base_val is None or base_val <= 0:
        return _null("missing positive prior_base_value to compute implied growth", quote, outcome="abstained")
    implied = (((midpoint - base_val) / abs(base_val)) * Decimal("100")).quantize(Decimal("0.01"))
    if not implied.is_finite() or implied <= Decimal("-99") or implied > Decimal("500"):
        return _null(f"implied growth_pct {implied} outside (-99, 500]", quote, outcome="invalid")
    return {
        "growth_pct": str(implied),
        "metric_basis": clean_basis,
        "fiscal_period": fiscal_period,
        "evidence_quote": quote,
        "reason": reason,
        "outcome": "accepted",
    }


def extract_company_guidance(
    connection: Any | None,
    *,
    cik: int,
    accession: str,
    form: str,
    issuer_label: str,
    filing_text: str,
    prior_baselines: dict[str, Decimal] | None = None,
    reference_year: int | None = None,
    caller: str = "company_guidance_extract",
    standard: str = "company_guidance",
    persist: bool = True,
    transport: Transport | None = None,
    now: Callable[[], datetime] = _utcnow,
    model: str | None = None,
    decoding: DecodingSpec | None = None,
    exact_decoding_replay: bool = False,
) -> CompanyGuidanceExtraction:
    """Extract verbatim-verified management growth or range guidance from filing text."""
    excerpt = _extract_anchor_windows(filing_text, _GUIDANCE_EXCERPT_RE)
    baseline_note = ""
    if prior_baselines:
        parts = [f"{k}_base={v}" for k, v in sorted(prior_baselines.items()) if v is not None]
        if parts:
            baseline_note = f"\nPrior comparable baselines (USD or per-share): {', '.join(parts)}"
    user = f"Issuer: {issuer_label} (CIK {cik:010d}), form {form}, accession {accession}.{baseline_note}\nExcerpts:\n{excerpt}"
    inv = invoke(
        connection,
        task=COMPANY_GUIDANCE_TASK,
        cik=cik,
        accession=accession,
        user_content=user,
        caller=caller,
        standard=standard,
        parse=lambda c: _parse_company_guidance(
            c,
            filing_text,
            prior_baselines=prior_baselines,
            reference_year=reference_year,
        ),
        refusal=lambda d: {
            "growth_pct": None,
            "metric_basis": None,
            "fiscal_period": None,
            "evidence_quote": "",
            "reason": d,
            "outcome": "abstained",
        },
        persist=persist,
        transport=transport,
        now=now,
        model=model,
        decoding=decoding,
        exact_decoding_replay=exact_decoding_replay,
    )
    raw_g = inv.decision.get("growth_pct")
    parsed_g: Decimal | None = None
    if raw_g is not None:
        try:
            parsed_g = Decimal(str(raw_g))
        except Exception:  # noqa: BLE001
            parsed_g = None
    return CompanyGuidanceExtraction(
        growth_pct=parsed_g,
        metric_basis=inv.decision.get("metric_basis"),
        fiscal_period=inv.decision.get("fiscal_period"),
        evidence_quote=str(inv.decision.get("evidence_quote") or ""),
        reason=str(inv.decision.get("reason") or ""),
        invocation=inv,
    )


SEGMENT_TABLE_PROMPT_VERSION = "segment-table-extract:v1"
SEGMENT_TABLE_INSTRUCTIONS = (
    "You extract reportable operating segment revenues (for the latest annual fiscal year matching consolidated revenue) "
    "from filing excerpts and segment note tables. Convert figures to full USD using the table scale (e.g. $ in millions "
    "-> multiply by 1000000). Include a concise 1-sentence business description per segment if stated. "
    "Respond ONLY with JSON: "
    '{"segments": [{"name": "<segment>", "revenue_usd": "<exact numeric string>", '
    '"description": "<short segment business summary>"}], "reason": "<short note>"}.'
)
SEGMENT_TABLE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "segments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "revenue_usd": {"type": ["string", "number"]},
                    "description": {"type": ["string", "null"]},
                },
                "required": ["name", "revenue_usd"],
            },
        },
        "reason": {"type": "string"},
    },
    "required": ["segments", "reason"],
}
SEGMENT_TABLE_TASK = ModelTask(
    prompt_version=SEGMENT_TABLE_PROMPT_VERSION,
    instructions=SEGMENT_TABLE_INSTRUCTIONS,
    response_schema=SEGMENT_TABLE_SCHEMA,
    max_tokens=1_200,
    timeout_seconds=60,
    wire_format="json_object",
)


@dataclass(frozen=True)
class SegmentTableExtraction:
    parts: tuple[tuple[str, Decimal], ...]
    descriptions: dict[str, str]
    reason: str
    invocation: ModelInvocation


def _bound_segment_text(filing_text: str, budget: int = 120_000) -> str:
    if len(filing_text) <= budget:
        return filing_text
    pattern = re.compile(r"segment|disaggregat|reportable|operating\s+segments|reconcil", re.IGNORECASE)
    spans: list[tuple[int, int]] = []
    used = 0
    for match in pattern.finditer(filing_text):
        ws, we = max(0, match.start() - 2_000), min(len(filing_text), match.end() + 4_000)
        if spans and ws <= spans[-1][1]:
            prev_s, prev_e = spans[-1]
            added = max(0, we - prev_e)
            if used + added <= budget:
                spans[-1] = (prev_s, max(prev_e, we))
                used += added
            continue
        if used + (we - ws) > budget:
            break
        spans.append((ws, we))
        used += we - ws
    if not spans:
        return filing_text[:budget]
    return "\n...\n".join(filing_text[s:e] for s, e in spans)


def _parse_segment_table(content: str) -> dict[str, Any]:
    parsed = _parse_json_payload(content)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("segments"), list):
        return {"segments": [], "reason": "unparseable", "outcome": "invalid"}
    cleaned: list[dict[str, str]] = []
    for item in parsed["segments"]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        raw_rev = item.get("revenue_usd")
        if not name or raw_rev is None:
            continue
        try:
            dec = Decimal(str(raw_rev).replace(",", "").strip())
        except Exception:  # noqa: BLE001
            continue
        if dec <= 0:
            continue
        cleaned.append(
            {
                "name": name[:120],
                "revenue_usd": str(dec),
                "description": str(item.get("description") or "").strip()[:240],
            }
        )
    return {
        "segments": cleaned,
        "reason": str(parsed.get("reason") or "ok")[:200],
        "outcome": "accepted" if cleaned else "abstained",
    }


def extract_segment_revenue_from_filing(
    connection: Any | None,
    *,
    cik: int,
    accession: str,
    issuer_label: str,
    consolidated_revenue: Decimal,
    period_end: str,
    filing_text: str,
    caller: str = "segment_extraction",
    standard: str = "segment_revenue",
    persist: bool = True,
    transport: Transport | None = None,
    now: Callable[[], datetime] = _utcnow,
    model: str | None = None,
    decoding: DecodingSpec | None = None,
    exact_decoding_replay: bool = False,
) -> SegmentTableExtraction:
    """Fallback LLM extraction of segment revenue partition when iXBRL tags are absent."""
    bounded = _bound_segment_text(filing_text)
    user = (
        f"Issuer: {issuer_label} (CIK {cik:010d}), accession {accession}.\n"
        f"Target period_end={period_end}, consolidated_revenue_usd={consolidated_revenue}.\n"
        f"Excerpts:\n{bounded}"
    )
    inv = invoke(
        connection,
        task=SEGMENT_TABLE_TASK,
        cik=cik,
        accession=accession,
        user_content=user,
        caller=caller,
        standard=standard,
        parse=_parse_segment_table,
        refusal=lambda d: {"segments": [], "reason": d, "outcome": "abstained"},
        persist=persist,
        transport=transport,
        now=now,
        model=model,
        decoding=decoding,
        exact_decoding_replay=exact_decoding_replay,
    )
    parts: list[tuple[str, Decimal]] = []
    descriptions: dict[str, str] = {}
    for row in inv.decision.get("segments") or []:
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        try:
            val = Decimal(str(row["revenue_usd"]))
        except Exception:  # noqa: BLE001
            continue
        parts.append((name, val))
        if desc := str(row.get("description") or "").strip():
            descriptions[name] = desc
    return SegmentTableExtraction(
        parts=tuple(parts),
        descriptions=descriptions,
        reason=str(inv.decision.get("reason") or ""),
        invocation=inv,
    )


LISTING_UNIT_RATIO_TASK = ModelTask(
    prompt_version="listing-unit-ratio:v1",
    instructions=(
        "Determine listing_units_per_share (number of listed depositary/ADR shares or common shares needed for "
        "one underlying ordinary share, as a positive decimal, e.g. '1' ADS representing '5' ordinary shares -> 0.2; "
        "'10' ADS representing '1' ordinary share -> 10; plain common stock -> 1). Respond null if ambiguous. "
        'Respond ONLY with JSON: {"listing_units_per_share": "<positive decimal string or null>", "reason": "<short note>"}.'
    ),
    response_schema={
        "type": "object",
        "properties": {
            "listing_units_per_share": {"type": ["string", "number", "null"]},
            "reason": {"type": "string"},
        },
        "required": ["listing_units_per_share", "reason"],
    },
    max_tokens=200,
    timeout_seconds=30,
    wire_format="json_object",
)


def _parse_listing_unit_ratio(content: str) -> dict[str, Any]:
    parsed = _parse_json_payload(content)
    if not isinstance(parsed, dict):
        return {"listing_units_per_share": None, "reason": "unparseable", "outcome": "invalid"}
    raw = parsed.get("listing_units_per_share")
    if raw is None:
        return {"listing_units_per_share": None, "reason": str(parsed.get("reason") or "null"), "outcome": "abstained"}
    try:
        dec = Decimal(str(raw).strip())
    except Exception:  # noqa: BLE001
        return {"listing_units_per_share": None, "reason": "non_decimal", "outcome": "invalid"}
    if dec <= 0 or dec < Decimal("0.0001") or dec > Decimal("10000"):
        return {"listing_units_per_share": None, "reason": "out_of_bounds", "outcome": "invalid"}
    return {
        "listing_units_per_share": str(dec),
        "reason": str(parsed.get("reason") or "ok")[:160],
        "outcome": "accepted",
    }


def extract_listing_unit_ratio_from_title(
    connection: Any | None,
    *,
    title: str,
    accession: str,
    ticker: str,
    registrants: Sequence[str] = (),
    caller: str = "listing_unit_ratio",
    persist: bool = False,
    transport: Transport | None = None,
) -> Decimal | None:
    """Constrained LLM fallback returning positive listing_units_per_share for unparsed cover titles."""
    user = f"Ticker: {ticker}\nRegistrants: {', '.join(registrants)}\nCover title: {title}"
    inv = invoke(
        connection,
        task=LISTING_UNIT_RATIO_TASK,
        cik=None,
        subject_key=f"cover:{accession}:{ticker}",
        accession=accession or "cover",
        user_content=user,
        caller=caller,
        standard="listing_unit_ratio",
        parse=_parse_listing_unit_ratio,
        refusal=lambda d: {"listing_units_per_share": None, "reason": d, "outcome": "abstained"},
        persist=persist,
        transport=transport,
    )
    raw = inv.decision.get("listing_units_per_share")
    if raw is None:
        return None
    try:
        dec = Decimal(str(raw))
    except Exception:  # noqa: BLE001
        return None
    return dec if dec > 0 else None
