"""Read-only post-deploy production surface check (no secrets)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
from collections.abc import Callable, Sequence
from contextlib import ExitStack, nullcontext
from functools import partial

import httpx
from infra2_sdk.http import create_http_client
from infra2_sdk.telemetry import redact

HttpGet = Callable[[str], tuple[int, str]]
HttpRequest = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], str]]

# The data engine publishes its new git sha 50 to 85 s after deploy returns
# (measured 2026-11-30: the gate stopped at 48.7 s and the new sha served within 35 s).
# The retry window must cover that startup lag with margin.
DEFAULT_RETRY_TIMEOUT_SECONDS = 150.0
# One HTTP request gets this timeout at most. A redirect hop is one request.
HTTP_TIMEOUT_SECONDS = 15.0
WEB_ROUTES = ("/", "/login")
# After the retry window, /api/health and each web route can use one more HTTP timeout.
HARD_END_MARGIN_SECONDS = (1 + len(WEB_ROUTES)) * HTTP_TIMEOUT_SECONDS
_HTTP_SCHEMES = ("http", "https")
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
MAX_REDIRECTIONS = 10


def hard_end_seconds(retry_timeout_seconds: float) -> float:
    """Return the time from the start of the check to its hard end.

    The default getter starts no request at or after the hard end. The socket timeout of
    each request does not go past the hard end. A socket timeout limits the connect and
    each read. It does not limit a slow name lookup or a response that comes in slow
    parts, so the hard end is not a limit for the full run.
    The hook runner stops this check at its `timeout_seconds` in
    runtime-hooks.manifest.json. The hard end must fit in that timeout (#1973, #1977).
    """
    return max(0.0, retry_timeout_seconds) + HARD_END_MARGIN_SECONDS


def _hard_end_request_hook(
    *,
    timeout: float,
    hard_end: float | None,
    now_fn: Callable[[], float],
) -> Callable[[httpx.Request], None]:
    """Enforce scheme safety and clamp each request/redirect hop timeout against ``hard_end``."""

    def _on_request(request: httpx.Request) -> None:
        scheme = request.url.scheme
        if scheme not in _HTTP_SCHEMES:
            raise httpx.UnsupportedProtocol(f"unsupported URL scheme: {scheme!r}")
        left = timeout if hard_end is None else min(timeout, hard_end - now_fn())
        if left <= 0:
            raise httpx.TimeoutException("no time left before the hard end of the check", request=request)
        request.extensions["timeout"] = httpx.Timeout(left, connect=min(5.0, left)).as_dict()

    return _on_request


def default_http_get(
    *,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    hard_end: float | None = None,
    now_fn: Callable[[], float] = time.monotonic,
    client: httpx.Client | None = None,
) -> HttpGet:
    """Return an HTTP GET helper backed by ``infra2_sdk.http.create_http_client``."""

    def _get(url: str) -> tuple[int, str]:
        scheme = urllib.parse.urlparse(url).scheme
        if scheme not in _HTTP_SCHEMES:
            raise ValueError(f"unsupported URL scheme: {scheme!r}")
        left = timeout if hard_end is None else min(timeout, hard_end - now_fn())
        if left <= 0:
            return 0, "no time left before the hard end of the check"
        headers = {"Accept": "application/json, text/html", "User-Agent": "truealpha-ops-audit/1.0"}
        try:
            client_cm = (
                nullcontext(client)
                if client is not None
                else create_http_client(
                    follow_redirects=True,
                    max_redirects=MAX_REDIRECTIONS,
                    timeout=left,
                    max_attempts=1,
                    event_hooks={
                        "request": [_hard_end_request_hook(timeout=timeout, hard_end=hard_end, now_fn=now_fn)]
                    },
                )
            )
            with client_cm as active:
                resp = active.get(url, headers=headers, follow_redirects=True, timeout=left)
            return int(resp.status_code), resp.content.decode("utf-8", errors="replace")
        except (httpx.HTTPError, OSError) as exc:
            return 0, redact(str(exc) or type(exc).__name__)

    return _get


def _http_problem(url: str, status: int, body: str) -> str:
    """Name the URL. Status 0 means that no HTTP response came, so add the reason."""
    return f"{url} returned HTTP {status}" + (f" ({body})" if status == 0 and body else "")


def default_http_request(
    *,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    hard_end: float | None = None,
    now_fn: Callable[[], float] = time.monotonic,
    client: httpx.Client | None = None,
) -> HttpRequest:
    """Return an HTTP request helper that does not follow redirects and returns (status, headers, body)."""

    def _collect_headers(raw_headers: httpx.Headers) -> dict[str, str]:
        out = {str(k).lower(): str(v) for k, v in raw_headers.items()}
        cookies = raw_headers.get_list("set-cookie")
        if cookies:
            out["set-cookie"] = "; ".join(cookies)
        return out

    def _request(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, dict[str, str], str]:
        scheme = urllib.parse.urlparse(url).scheme
        if scheme not in _HTTP_SCHEMES:
            raise ValueError(f"unsupported URL scheme: {scheme!r}")
        left = timeout if hard_end is None else min(timeout, hard_end - now_fn())
        if left <= 0:
            return 0, {}, "no time left before the hard end of the check"
        req_headers = {"User-Agent": "truealpha-ops-audit/1.0", **headers}
        try:
            client_cm = (
                nullcontext(client)
                if client is not None
                else create_http_client(follow_redirects=False, timeout=left, max_attempts=1)
            )
            with client_cm as active:
                resp = active.request(
                    method, url, headers=req_headers, content=body, follow_redirects=False, timeout=left
                )
            return int(resp.status_code), _collect_headers(resp.headers), resp.content.decode("utf-8", errors="replace")
        except (httpx.HTTPError, OSError) as exc:
            return 0, {}, redact(str(exc) or type(exc).__name__)

    return _request


def _extract_session_cookie(set_cookie: str) -> str:
    for part in set_cookie.split(","):
        for segment in part.split(";"):
            trimmed = segment.strip()
            if trimmed.startswith("truealpha_session="):
                return trimmed
    return ""


def _probe_auth_login(base: str, email: str, password: str, requester: HttpRequest) -> list[str]:
    """Verify POST /api/v1/auth/login succeeds and an issued session cookie validates on /api/v1/auth/session."""
    login_url = f"{base}/api/v1/auth/login"
    payload = json.dumps({"email": email, "password": password}).encode("utf-8")
    status, headers, body = requester(
        "POST",
        login_url,
        {"Content-Type": "application/json", "Accept": "application/json"},
        payload,
    )
    if status != 200:
        return [_http_problem(login_url, status, body)]
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        return [f"{login_url} returned invalid JSON: {exc}"]
    if not isinstance(data, dict) or data.get("ok") is not True or not data.get("principal_id"):
        return [f"{login_url} returned unexpected login payload"]

    cookie = _extract_session_cookie(headers.get("set-cookie", ""))
    if cookie:
        session_url = f"{base}/api/v1/auth/session"
        s_status, _, s_body = requester(
            "GET",
            session_url,
            {"Cookie": cookie, "Accept": "application/json"},
            None,
        )
        if s_status != 200:
            return [_http_problem(session_url, s_status, s_body)]
        try:
            s_data = json.loads(s_body)
        except json.JSONDecodeError as exc:
            return [f"{session_url} returned invalid JSON: {exc}"]
        if not isinstance(s_data, dict) or s_data.get("authenticated") is not True:
            return [f"{session_url} did not report authenticated=true"]
    return []


def _parse_mcp_json_body(body: str) -> dict[str, object] | None:
    """Parse an MCP HTTP response body encoded as JSON or SSE `data:` framing."""
    stripped = body.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass

    data_lines: list[str] = []
    for line in body.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif not line.strip() and data_lines:
            candidate = "\n".join(data_lines)
            data_lines.clear()
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    if data_lines:
        try:
            parsed = json.loads("\n".join(data_lines))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def _probe_mcp_initialize(base: str, mcp_token: str, requester: HttpRequest, *, check_unauth: bool = True) -> list[str]:
    """Verify /api/mcp/ fails closed without bearer auth and serves initialize + tools/list with a token."""
    mcp_url = f"{base}/api/mcp/"
    init_payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "truealpha-prod-surface", "version": "1.0"},
            },
        }
    ).encode("utf-8")
    base_headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

    if check_unauth:
        unauth_status, _, unauth_body = requester("POST", mcp_url, base_headers, init_payload)
        if unauth_status != 401:
            detail = f" ({unauth_body})" if unauth_status == 0 and unauth_body else ""
            return [f"{mcp_url} unauthenticated initialize returned HTTP {unauth_status}{detail}, expected 401"]

    if mcp_token:
        auth_headers = {**base_headers, "Authorization": f"Bearer {mcp_token}"}
        auth_status, auth_resp_headers, auth_body = requester("POST", mcp_url, auth_headers, init_payload)
        if auth_status != 200:
            return [_http_problem(mcp_url, auth_status, auth_body)]
        init_data = _parse_mcp_json_body(auth_body)
        session_id = auth_resp_headers.get("mcp-session-id", "").strip()
        has_protocol_version = "protocolVersion" in auth_body or (
            isinstance(init_data, dict)
            and isinstance(result := init_data.get("result"), dict)
            and bool(result.get("protocolVersion"))
        )
        if not has_protocol_version and not session_id:
            return [f"{mcp_url} initialize returned HTTP 200 without protocolVersion or mcp-session-id"]

        session_headers = {**auth_headers, **({"mcp-session-id": session_id} if session_id else {})}
        notif_payload = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode("utf-8")
        notif_status, _, notif_body = requester("POST", mcp_url, session_headers, notif_payload)
        if notif_status not in (200, 202, 204):
            return [_http_problem(mcp_url, notif_status, notif_body)]

        list_payload = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}).encode("utf-8")
        list_status, _, list_body = requester("POST", mcp_url, session_headers, list_payload)
        if list_status != 200:
            return [_http_problem(mcp_url, list_status, list_body)]
        list_data = _parse_mcp_json_body(list_body)
        tools = (
            list_result.get("tools")
            if isinstance(list_data, dict) and isinstance(list_result := list_data.get("result"), dict)
            else None
        )
        if not isinstance(tools, list) or len(tools) == 0:
            return [f"{mcp_url} tools/list returned empty or invalid tools payload"]
    return []


def _matches_version_ref(actual: str, expected: str) -> bool:
    if not actual or actual == "unknown":
        return False
    if expected.startswith("v"):
        return actual == expected
    return actual.startswith(expected) or expected.startswith(actual)


def _probe_health_once(
    health_url: str,
    expected: str,
    getter: HttpGet,
    *,
    skip_health_identity: bool = False,
) -> list[str]:
    problems: list[str] = []
    status, body = getter(health_url)
    if status != 200:
        return [_http_problem(health_url, status, body)]
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        return [f"{health_url} returned invalid JSON: {exc}"]
    if not isinstance(payload, dict):
        return [f"{health_url} did not return a JSON object"]

    if not skip_health_identity:
        health_status = payload.get("status")
        if health_status is not None and health_status != "healthy":
            reasons = payload.get("reasons")
            suffix = f" ({reasons!r})" if reasons else ""
            problems.append(f"{health_url} reported status={health_status!r}{suffix}")

        raw_version = str(payload.get("version") or "").strip()
        raw_git_sha = str(payload.get("git_sha") or "").strip()
        hex_git_sha_matches = bool(
            expected
            and expected != "local"
            and expected.startswith("v")
            and raw_version == expected
            and _HEX_SHA_RE.fullmatch(raw_git_sha)
        )
        if expected and expected != "local":
            candidates = [
                v
                for key in ("git_sha", "version")
                if isinstance(v := payload.get(key), str) and v.strip() and v.strip() != "unknown"
            ]
            if not candidates or not any(_matches_version_ref(v.strip(), expected) for v in candidates):
                problems.append(
                    f"{health_url} version/git_sha ({payload.get('version')!r}/{payload.get('git_sha')!r}) "
                    f"does not match APP_VERSION_REF={expected!r}"
                )

        de_sha = payload.get("data_engine_git_sha")
        if not isinstance(de_sha, str) or not de_sha.strip() or de_sha.strip() == "unknown":
            problems.append(f"{health_url} missing or unknown data_engine_git_sha: {de_sha!r}")
        elif expected and expected != "local":
            de_clean = de_sha.strip()
            de_ok = _matches_version_ref(de_clean, expected) or (
                hex_git_sha_matches and _matches_version_ref(de_clean, raw_git_sha)
            )
            if not de_ok:
                problems.append(
                    f"{health_url} data_engine_git_sha={de_sha!r} does not match APP_VERSION_REF={expected!r}"
                )

    pointers = payload.get("governed_pointers")
    if not isinstance(pointers, list) or len(pointers) == 0:
        problems.append(f"{health_url} governed_pointers must be a non-empty list, got {pointers!r}")
    else:
        stale = [
            str(item.get("universe_id", "unknown"))
            for item in pointers
            if isinstance(item, dict) and item.get("freshness") == "stale"
        ]
        if stale:
            print(f"prod_surface: warning: stale governed_pointers ({', '.join(stale)})", flush=True)

    verdicts = payload.get("nightly_verdicts")
    if isinstance(verdicts, list):
        failing = [
            str(item.get("check") or item.get("name") or "unknown")
            for item in verdicts
            if isinstance(item, dict) and item.get("ok") is False
        ]
        if failing:
            print(f"prod_surface: warning: red nightly_verdicts ({', '.join(failing)})", flush=True)

    return problems


def _probe_web_route_once(url: str, getter: HttpGet) -> list[str]:
    status, body = getter(url)
    return [] if status == 200 else [_http_problem(url, status, body)]


def _poll_until_clear(
    probe: Callable[[], list[str]],
    *,
    deadline: float,
    interval: float,
    now_fn: Callable[[], float],
    sleep_fn: Callable[[float], None],
) -> list[str]:
    problems = probe()
    while problems:
        remaining = deadline - now_fn()
        if remaining <= 0:
            break
        print(f"prod_surface: waiting ({redact(problems[0])})", flush=True)
        sleep_fn(min(interval, remaining) if interval > 0 else 0.0)
        problems = probe()
    return problems


def verify_prod_surface(
    app_url: str,
    *,
    version_ref: str = "",
    http_get: HttpGet | None = None,
    retry_timeout_seconds: float = 0.0,
    retry_interval_seconds: float = 3.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], float] = time.monotonic,
    auth_email: str = "",
    auth_password: str = "",
    mcp_token: str = "",
    check_auth_mcp: bool = False,
    check_mcp_unauth: bool = False,
    skip_mcp_unauth: bool = False,
    skip_health_identity: bool = False,
    http_request: HttpRequest | None = None,
) -> list[str]:
    """Verify /api/health metadata, Next.js SSR / and /login endpoints, and optional auth/MCP seams.

    The poll ends with the retry window. The default getter starts no request at or after
    the hard end (`hard_end_seconds`), and the socket timeout of each request does not go
    past it. An injected `http_get` controls its own time.
    """
    if check_mcp_unauth and skip_mcp_unauth:
        raise ValueError("check_mcp_unauth and skip_mcp_unauth are mutually exclusive")
    base = app_url.strip().rstrip("/")
    if not base:
        return ["APP_URL is required"]
    expected = version_ref.strip()
    start = now_fn()
    deadline = start + max(0.0, retry_timeout_seconds)
    hard_end = start + hard_end_seconds(retry_timeout_seconds)

    with ExitStack() as stack:
        shared_client = (
            stack.enter_context(
                create_http_client(
                    follow_redirects=False,
                    max_redirects=MAX_REDIRECTIONS,
                    timeout=HTTP_TIMEOUT_SECONDS,
                    max_attempts=1,
                    event_hooks={
                        "request": [
                            _hard_end_request_hook(
                                timeout=HTTP_TIMEOUT_SECONDS,
                                hard_end=hard_end,
                                now_fn=now_fn,
                            )
                        ]
                    },
                )
            )
            if http_get is None or http_request is None
            else None
        )
        getter = http_get or default_http_get(hard_end=hard_end, now_fn=now_fn, client=shared_client)

        problems = _poll_until_clear(
            partial(
                _probe_health_once,
                f"{base}/api/health",
                expected,
                getter,
                skip_health_identity=skip_health_identity,
            ),
            deadline=deadline,
            interval=retry_interval_seconds,
            now_fn=now_fn,
            sleep_fn=sleep_fn,
        )

        for path in WEB_ROUTES:
            url = f"{base}{path}"
            problems.extend(
                _poll_until_clear(
                    partial(_probe_web_route_once, url, getter),
                    deadline=deadline,
                    interval=retry_interval_seconds,
                    now_fn=now_fn,
                    sleep_fn=sleep_fn,
                )
            )

        email = auth_email.strip()
        token = mcp_token.strip()
        run_auth = bool(email and auth_password)
        if check_auth_mcp and not run_auth:
            problems.append("TA_EMAIL and TA_PASSWORD are required when --check-auth-mcp is enabled")
        else:
            requester: HttpRequest | None = None
            if run_auth:
                requester = http_request or default_http_request(hard_end=hard_end, now_fn=now_fn, client=shared_client)
                problems.extend(_probe_auth_login(base, email, auth_password, requester))
            run_mcp_unauth = (not skip_mcp_unauth) and (run_auth or check_mcp_unauth)
            if run_mcp_unauth or token:
                requester = (
                    requester
                    or http_request
                    or default_http_request(hard_end=hard_end, now_fn=now_fn, client=shared_client)
                )
                problems.extend(_probe_mcp_initialize(base, token, requester, check_unauth=run_mcp_unauth))

    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-url", default=os.environ.get("APP_URL", ""))
    parser.add_argument("--version-ref", default=os.environ.get("APP_VERSION_REF", ""))
    parser.add_argument("--retry-timeout", type=float, default=DEFAULT_RETRY_TIMEOUT_SECONDS)
    parser.add_argument("--check-auth-mcp", action="store_true")
    mcp_group = parser.add_mutually_exclusive_group()
    mcp_group.add_argument("--check-mcp-unauth", action="store_true")
    mcp_group.add_argument("--skip-mcp-unauth", action="store_true")
    parser.add_argument("--skip-health-identity", action="store_true")
    parser.add_argument("--auth-email", default=os.environ.get("TA_EMAIL", ""))
    parser.add_argument("--auth-password", default=os.environ.get("TA_PASSWORD", ""))
    parser.add_argument("--mcp-token", default=os.environ.get("MCP_BEARER_TOKEN", ""))
    args = parser.parse_args(list(argv) if argv is not None else None)
    problems = verify_prod_surface(
        args.app_url,
        version_ref=args.version_ref,
        retry_timeout_seconds=args.retry_timeout,
        auth_email=args.auth_email,
        auth_password=args.auth_password,
        mcp_token=args.mcp_token,
        check_auth_mcp=args.check_auth_mcp,
        check_mcp_unauth=args.check_mcp_unauth,
        skip_mcp_unauth=args.skip_mcp_unauth,
        skip_health_identity=args.skip_health_identity,
    )
    if problems:
        for problem in problems:
            print(f"prod_surface check failed: {redact(problem)}", file=sys.stderr)
        return 1
    print(f"prod_surface: ok ({args.app_url.rstrip('/')})")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
