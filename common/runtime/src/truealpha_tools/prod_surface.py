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
    """Send one GET and follow no redirect. Return (status, redirect target header, body).

    The target is the `Location` header, else the `URI` header, as in urllib.request.
    """
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"Accept": "application/json, text/html", "User-Agent": "truealpha-ops-audit/1.0"},
    )
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as resp:
            return int(resp.status), "", resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        target_header = "Location" if "Location" in exc.headers else "URI"
        return int(exc.code), exc.headers.get(target_header) or "", exc.read().decode("utf-8", errors="replace")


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
            # urllib.request normalizes and quotes a redirect target in this way before it
            # follows it: an empty path becomes "/", so both forms count as one target.
            parts = urllib.parse.urlparse(location)
            if not parts.path and parts.netloc:
                location = urllib.parse.urlunparse(parts._replace(path="/"))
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
    elif expected.startswith("v") and de_sha.strip() != expected:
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
) -> list[str]:
    """Verify /api/health metadata and Next.js SSR / and /login endpoints.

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
    getter = http_get or default_http_get(hard_end=start + hard_end_seconds(retry_timeout_seconds), now_fn=now_fn)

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

    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-url", default=os.environ.get("APP_URL", ""))
    parser.add_argument("--version-ref", default=os.environ.get("APP_VERSION_REF", ""))
    parser.add_argument("--retry-timeout", type=float, default=DEFAULT_RETRY_TIMEOUT_SECONDS)
    args = parser.parse_args(list(argv) if argv is not None else None)
    problems = verify_prod_surface(
        args.app_url,
        version_ref=args.version_ref,
        retry_timeout_seconds=args.retry_timeout,
    )
    if problems:
        for problem in problems:
            print(f"prod_surface check failed: {problem}", file=sys.stderr)
        return 1
    print(f"prod_surface: ok ({args.app_url.rstrip('/')})")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
