"""Gate step: `/api/health` reports the commit of the release under test as `data_engine_git_sha`.

infra2-sdk's `surface` compares only the standard `git_sha`; the data engine's commit is the App's
own fact. The data engine writes it when its Dagster definitions load, which can come after the
deploy ends, so this step reads until the commit matches or `--until` (epoch seconds) passes. The
last read happens at `--until`, as in `surface`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence

from infra2_sdk.http import create_http_client

_SHA = re.compile(r"[0-9a-f]{7,64}")
_REQUEST_TIMEOUT_SECONDS = 4.0

HealthGet = Callable[[str], str]


def expected_commit(environ: Mapping[str, str]) -> str:
    """The hex commit the gate runs for: `APP_COMMIT_SHA`, else a hex `APP_VERSION_REF`, else ``""``."""
    for name in ("APP_COMMIT_SHA", "APP_VERSION_REF"):
        value = environ.get(name, "").strip().lower()
        if _SHA.fullmatch(value):
            return value
    return ""


def reports(got: str, want: str) -> bool:
    """`got` is a known value and, when a commit is expected, a hex prefix match of it."""
    if got in ("", "unknown"):
        return False
    return not want or bool(_SHA.fullmatch(got) and (got.startswith(want) or want.startswith(got)))


def read_data_engine_sha(url: str) -> str:
    with create_http_client(
        timeout=_REQUEST_TIMEOUT_SECONDS,
        user_agent="truealpha-ops-audit/1.0",
        follow_redirects=True,
    ) as client:
        resp = client.get(url)
    resp.raise_for_status()
    return str(json.loads(resp.content).get("data_engine_git_sha") or "").strip().lower()


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    get: HealthGet = read_data_engine_sha,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="the /api/health URL of the deployed App")
    parser.add_argument("--until", type=float, required=True, help="epoch seconds of the last read")
    parser.add_argument("--interval-seconds", type=float, default=3.0)
    args = parser.parse_args(argv)
    want = expected_commit(os.environ if environ is None else environ)
    started = now()
    reads = 0
    while True:
        reads += 1
        try:
            got, problem = get(args.url), ""
        except Exception as exc:  # noqa: BLE001 - an unreadable answer is a failed read, retried until `--until`
            got, problem = "", f"unreadable ({type(exc).__name__}: {exc})"
        if reports(got, want):
            print(f"data_engine_sha ok: read {reads} matched after {now() - started:.1f} s ({got[:12]})", flush=True)
            return 0
        remaining = args.until - now()
        if remaining <= 0:
            print(
                f"data_engine_sha FAIL: {reads} reads over {now() - started:.1f} s, "
                f"data_engine_git_sha {problem or repr(got)}, expected {want or 'any known value'!r}",
                file=sys.stderr,
            )
            return 1
        sleep(min(args.interval_seconds, remaining))


if __name__ == "__main__":
    raise SystemExit(main())
