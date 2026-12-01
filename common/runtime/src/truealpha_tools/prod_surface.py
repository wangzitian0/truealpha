"""Read-only post-deploy production surface check (stdlib only, no secrets)."""

from __future__ import annotations

import argparse
import json
import os
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from functools import partial

HttpGet = Callable[[str], tuple[int, str]]
HttpRequest = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], str]]

# The data engine publishes its new git sha 50 to 85 s after the deploy command returns
# (2026-11-30, PROD v3.2.81: the gate gave up after 48.7 s with the old sha; the new sha was
# served within 35 s after that). The window must cover that with margin.
DEFAULT_RETRY_TIMEOUT_SECONDS = 150.0
# One HTTP request gets this timeout at most. A redirect hop is one request.
HTTP_TIMEOUT_SECONDS = 15.0
WEB_ROUTES = ("/", "/login")
# After the retry window, /api/health and each web route can use one more HTTP timeout.
HARD_END_MARGIN_SECONDS = (1 + len(WEB_ROUTES)) * HTTP_TIMEOUT_SECONDS
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_HTTP_SCHEMES = ("http", "https")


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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Report a redirect as a response. The getter follows it inside the time that is left."""

    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None


def _fetch_one(url: str, timeout: float) -> tuple[int, str, str]:
    """Send one GET and follow no redirect. Return (status, Location header, body)."""
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"Accept": "application/json, text/html", "User-Agent": "truealpha-ops-audit/1.0"},
    )
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as resp:
            return int(resp.status), "", resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.headers.get("Location") or "", exc.read().decode("utf-8", errors="replace")


def default_http_get(
    *,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    hard_end: float | None = None,
    now_fn: Callable[[], float] = time.monotonic,
) -> HttpGet:
    """Return a stdlib GET helper that follows redirects and returns (status, body).

    Each request, a redirect hop included, gets a socket timeout of `timeout` at most and
    of the time left to `hard_end` at most. `hard_end` is a time of `now_fn`. No request
    starts at or after `hard_end`. A socket timeout limits the connect and each read, not
    the full request. A transport error returns (0, reason).
    """

    def _get(url: str) -> tuple[int, str]:
        scheme = urllib.parse.urlparse(url).scheme
        if scheme not in _HTTP_SCHEMES:
            raise ValueError(f"unsupported URL scheme: {scheme!r}")
        visits: dict[str, int] = {}
        while True:
            left = timeout if hard_end is None else min(timeout, hard_end - now_fn())
            if left <= 0:
                return 0, "no time left before the hard end of the check"
            try:
                status, location, body = _fetch_one(url, left)
            except urllib.error.URLError as exc:
                return 0, str(exc.reason)
            except OSError as exc:  # A response timeout or a closed connection is not a URLError.
                return 0, str(exc) or type(exc).__name__
            if status not in _REDIRECT_STATUSES or not location:
                break
            # urllib.request quotes a redirect target in the same way before it follows it.
            location = urllib.parse.quote(location, encoding="iso-8859-1", safe=string.punctuation)
            target = urllib.parse.urljoin(url, location)
            if urllib.parse.urlparse(target).scheme not in _HTTP_SCHEMES:
                break
            # The loop rule of urllib.request: it does not request one target more than
            # `max_repeats` times, or more than `max_redirections` different targets.
            if visits.get(target, 0) >= _NoRedirect.max_repeats or len(visits) >= _NoRedirect.max_redirections:
                break
            visits[target] = visits.get(target, 0) + 1
            url = target
        return status, body

    return _get


def _http_problem(url: str, status: int, body: str) -> str:
    """Name the URL. Status 0 means that no HTTP response came, so add the reason."""
    return f"{url} returned HTTP {status}" + (f" ({body})" if status == 0 and body else "")


def default_http_request(
    *,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    hard_end: float | None = None,
    now_fn: Callable[[], float] = time.monotonic,
) -> HttpRequest:
    """Return a stdlib request helper that does not follow redirects and returns (status, headers, body)."""

    def _collect_headers(raw_headers: object) -> dict[str, str]:
        if raw_headers is None:
            return {}
        items = getattr(raw_headers, "items", lambda: ())()
        out = {str(k).lower(): str(v) for k, v in items}
        get_all = getattr(raw_headers, "get_all", None)
        if callable(get_all):
            cookies = get_all("Set-Cookie") or []
            if cookies:
                out["set-cookie"] = "; ".join(str(c) for c in cookies)
        return out

    def _request(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, dict[str, str], str]:
        scheme = urllib.parse.urlparse(url).scheme
        if scheme not in _HTTP_SCHEMES:
            raise ValueError(f"unsupported URL scheme: {scheme!r}")
        left = timeout if hard_end is None else min(timeout, hard_end - now_fn())
        if left <= 0:
            return 0, {}, "no time left before the hard end of the check"
        req_headers = {"User-Agent": "truealpha-ops-audit/1.0", **headers}
        req = urllib.request.Request(url, data=body, method=method, headers=req_headers)
        try:
            with urllib.request.build_opener(_NoRedirect).open(req, timeout=left) as resp:
                return int(resp.status), _collect_headers(resp.headers), resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            return int(exc.code), _collect_headers(exc.headers), exc.read().decode("utf-8", errors="replace")
        except urllib.error.URLError as exc:
            return 0, {}, str(exc.reason)
        except OSError as exc:
            return 0, {}, str(exc) or type(exc).__name__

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


def _probe_mcp_initialize(base: str, mcp_token: str, requester: HttpRequest) -> list[str]:
    """Verify /api/mcp/ fails closed without bearer auth and accepts initialize when a token is provided."""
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

    unauth_status, _, unauth_body = requester("POST", mcp_url, base_headers, init_payload)
    if unauth_status != 401:
        detail = f" ({unauth_body})" if unauth_status == 0 and unauth_body else ""
        return [f"{mcp_url} unauthenticated initialize returned HTTP {unauth_status}{detail}, expected 401"]

    if mcp_token:
        auth_headers = {**base_headers, "Authorization": f"Bearer {mcp_token}"}
        auth_status, auth_resp_headers, auth_body = requester("POST", mcp_url, auth_headers, init_payload)
        if auth_status != 200:
            return [_http_problem(mcp_url, auth_status, auth_body)]
        if "protocolVersion" not in auth_body and not auth_resp_headers.get("mcp-session-id"):
            return [f"{mcp_url} initialize returned HTTP 200 without protocolVersion or mcp-session-id"]
    return []


def _matches_version_ref(actual: str, expected: str) -> bool:
    if not actual or actual == "unknown":
        return False
    if expected.startswith("v"):
        return actual == expected
    return actual.startswith(expected) or expected.startswith(actual)


def _probe_health_once(health_url: str, expected: str, getter: HttpGet) -> list[str]:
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
    elif expected and expected != "local" and not _matches_version_ref(de_sha.strip(), expected):
        problems.append(f"{health_url} data_engine_git_sha={de_sha!r} does not match APP_VERSION_REF={expected!r}")

    pointers = payload.get("governed_pointers")
    if not isinstance(pointers, list) or len(pointers) == 0:
        problems.append(f"{health_url} governed_pointers must be a non-empty list, got {pointers!r}")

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
    http_request: HttpRequest | None = None,
) -> list[str]:
    """Verify /api/health metadata, Next.js SSR / and /login endpoints, and optional auth/MCP seams.

    The poll ends with the retry window. The default getter starts no request at or after
    the hard end (`hard_end_seconds`), and the socket timeout of each request does not go
    past it. An injected `http_get` controls its own time.
    """
    base = app_url.strip().rstrip("/")
    if not base:
        return ["APP_URL is required"]
    expected = version_ref.strip()
    start = now_fn()
    deadline = start + max(0.0, retry_timeout_seconds)
    hard_end = start + hard_end_seconds(retry_timeout_seconds)
    getter = http_get or default_http_get(hard_end=hard_end, now_fn=now_fn)

    problems = _poll_until_clear(
        partial(_probe_health_once, f"{base}/api/health", expected, getter),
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
    if check_auth_mcp or (email and auth_password):
        if not email or not auth_password:
            problems.append("TA_EMAIL and TA_PASSWORD are required when --check-auth-mcp is enabled")
        else:
            requester = http_request or default_http_request(hard_end=hard_end, now_fn=now_fn)
            problems.extend(_probe_auth_login(base, email, auth_password, requester))
            problems.extend(_probe_mcp_initialize(base, mcp_token.strip(), requester))

    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-url", default=os.environ.get("APP_URL", ""))
    parser.add_argument("--version-ref", default=os.environ.get("APP_VERSION_REF", ""))
    parser.add_argument("--retry-timeout", type=float, default=DEFAULT_RETRY_TIMEOUT_SECONDS)
    parser.add_argument("--check-auth-mcp", action="store_true")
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
    )
    if problems:
        for problem in problems:
            print(f"prod_surface check failed: {problem}", file=sys.stderr)
        return 1
    print(f"prod_surface: ok ({args.app_url.rstrip('/')})")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
