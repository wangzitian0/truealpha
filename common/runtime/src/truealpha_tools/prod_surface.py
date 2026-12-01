"""Read-only post-deploy production surface check (stdlib only, no secrets)."""

from __future__ import annotations

import argparse
import json
import os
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
# The hook runner stops this check at its `timeout_seconds` in runtime-hooks.manifest.json.
# The window plus one HTTP timeout for each probed URL must fit in that timeout. Then the
# check ends by itself and prints its mismatch message (#1973).
DEFAULT_RETRY_TIMEOUT_SECONDS = 150.0


def default_http_get(*, timeout: float = 15.0) -> HttpGet:
    """Return a stdlib GET helper that follows redirects and returns (status, body)."""

    def _get(url: str) -> tuple[int, str]:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(f"unsupported URL scheme: {parsed.scheme!r}")
        req = urllib.request.Request(
            url,
            method="GET",
            headers={"Accept": "application/json, text/html", "User-Agent": "truealpha-ops-audit/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                return int(resp.status), resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            return int(exc.code), exc.read().decode("utf-8", errors="replace")
        except urllib.error.URLError as exc:
            return 0, str(exc.reason)

    return _get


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
        return [f"{health_url} returned HTTP {status}"]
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
    page_status, _ = getter(url)
    return [] if page_status == 200 else [f"{url} returned HTTP {page_status}"]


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
    """Verify /api/health metadata and Next.js SSR / and /login endpoints."""
    base = app_url.strip().rstrip("/")
    if not base:
        return ["APP_URL is required"]
    getter = http_get or default_http_get()
    expected = version_ref.strip()
    deadline = now_fn() + max(0.0, retry_timeout_seconds)

    problems = _poll_until_clear(
        partial(_probe_health_once, f"{base}/api/health", expected, getter),
        deadline=deadline,
        interval=retry_interval_seconds,
        now_fn=now_fn,
        sleep_fn=sleep_fn,
    )

    for path in ("/", "/login"):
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
