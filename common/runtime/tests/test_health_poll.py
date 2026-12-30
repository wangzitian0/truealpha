"""Falsifiable unit tests for runtime-hooks.manifest.json and SDK delivery health polling CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import monotonic, time

import pytest
from truealpha_tools import data_engine_sha

pytestmark = pytest.mark.smoke

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_hooks_manifest() -> dict[str, object]:
    return json.loads((_REPO_ROOT / "runtime-hooks.manifest.json").read_text(encoding="utf-8"))


def test_delivery_poll_cli_sends_non_urllib_user_agent_and_checks_version() -> None:
    seen_ua: list[str] = []
    mode = ["200"]

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            ua = self.headers.get("User-Agent", "")
            seen_ua.append(ua)
            if not ua or ua.startswith("Python-urllib"):
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b"cloudflare 403 blocked")
                return
            if mode[0] == "redir":
                self.send_response(302)
                self.send_header("Location", "/api/health")
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"healthy","version":"v0.3.15","git_sha":"abcdef123456"}')

        def log_message(self, *args: object) -> None:
            return None

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    Thread(target=srv.serve_forever, daemon=True).start()
    try:
        ok = subprocess.run(
            [
                sys.executable,
                "-m",
                "infra2_sdk.delivery",
                "poll",
                "--url",
                f"http://127.0.0.1:{srv.server_port}/api/health",
                "--expected-version",
                "v0.3.15",
                "--expected-sha",
                "abcdef1",
                "--timeout-seconds",
                "2",
                "--interval-seconds",
                "0.2",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert ok.returncode == 0, ok.stderr
        assert seen_ua and all(ua.startswith("infra2-sdk/") for ua in seen_ua)

        mismatch = subprocess.run(
            [
                sys.executable,
                "-m",
                "infra2_sdk.delivery",
                "poll",
                "--url",
                f"http://127.0.0.1:{srv.server_port}/api/health",
                "--expected-version",
                "v0.3.99",
                "--timeout-seconds",
                "0.4",
                "--interval-seconds",
                "0.2",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert mismatch.returncode != 0

        mode[0] = "redir"
        redir = subprocess.run(
            [
                sys.executable,
                "-m",
                "infra2_sdk.delivery",
                "poll",
                "--url",
                f"http://127.0.0.1:{srv.server_port}/api/health",
                "--timeout-seconds",
                "0.4",
                "--interval-seconds",
                "0.2",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert redir.returncode != 0
    finally:
        srv.shutdown()
        srv.server_close()


def test_runtime_hooks_manifest_smoke_and_cells() -> None:
    manifest = _load_hooks_manifest()
    assert manifest["schema_version"] == 3
    assert manifest["service"] == "truealpha/app"
    # Raw SQL migrations are judged in CI by the catalog (db/check_migration_compat.sh); the
    # deploy gate compares nothing for them, so the manifest declares no schema_check.
    assert "schema_check" not in manifest
    checks = manifest["checks"]
    assert isinstance(checks, list)
    by_id = {row["id"]: row for row in checks}
    assert tuple(by_id["code_checks"]["cells"]) == ("local.pre",)
    assert tuple(by_id["code_checks_ci"]["cells"]) == ("ci.pre",)
    assert tuple(by_id["ruff_lint"]["cells"]) == ("ci.pre",)
    assert tuple(by_id["mypy"]["cells"]) == ("ci.pre",)
    assert tuple(by_id["health"]["cells"]) == ("preview.post", "staging.post", "prod.post", "scheduled_audit")
    assert tuple(by_id["walk_tree"]["cells"]) == ("preview.post", "staging.post", "prod.post")
    assert tuple(by_id["nightly_verdicts"]["cells"]) == ("scheduled_audit",)
    assert tuple(by_id["prod_verdicts"]["cells"]) == ("prod.post",)
    health_cmd = " ".join(by_id["health"]["argv"])
    assert "infra2_sdk.delivery surface" in health_cmd
    assert "--expect-status POST:/api/mcp/=401" in health_cmd
    # `surface` checks the standard `git_sha` only; the data engine's commit is the App's own step of this row.
    assert "--sha-" not in health_cmd
    assert "--expected-digest" in health_cmd and "--expected-version" in health_cmd
    assert health_cmd.index("infra2_sdk.delivery surface") < health_cmd.index("truealpha_tools.data_engine_sha")
    assert "truealpha_tools.nightly_verdicts" in " ".join(by_id["nightly_verdicts"]["argv"])
    assert by_id["nightly_verdicts"].get("bootstrap", "") == ""


_COMMIT = "a" * 40


class _Health(BaseHTTPRequestHandler):
    """The routes `health` probes. `data_engine_git_sha` is `stale_for` seconds old, then current."""

    stale_for = 0.0
    born = 0.0
    data_engine_git_sha: str | None = _COMMIT

    def _send(self, status: int, body: bytes = b"{}") -> None:
        self.send_response(status)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path != "/api/health":
            return self._send(200)
        payload: dict[str, str] = {"status": "healthy", "version": "v0.3.66", "git_sha": _COMMIT}
        if self.data_engine_git_sha is not None:
            stale = monotonic() - self.born < self.stale_for
            payload["data_engine_git_sha"] = "b" * 40 if stale else self.data_engine_git_sha
        self._send(200, json.dumps(payload).encode())

    def do_POST(self) -> None:  # noqa: N802
        self._send(401)

    def log_message(self, *args: object) -> None:
        return None


@pytest.fixture
def health_server():
    handler = type("Handler", (_Health,), {"born": monotonic()})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield handler, f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    srv.server_close()


def _run_health_row(
    url: str, environment: str, *, first_on_path: Path | None = None
) -> subprocess.CompletedProcess[str]:
    manifest = _load_hooks_manifest()
    checks = manifest["checks"]
    assert isinstance(checks, list)
    argv = next(row["argv"] for row in checks if row["id"] == "health")
    path = [str(Path(sys.executable).parent), "/usr/bin", "/bin"]
    env = {
        "APP_URL": url,
        "APP_COMMIT_SHA": _COMMIT,
        "APP_VERSION_REF": "v0.3.66",
        "ENVIRONMENT": environment,
        "PATH": ":".join([str(first_on_path), *path] if first_on_path else path),
    }
    return subprocess.run(argv, cwd=_REPO_ROOT, env=env, capture_output=True, text=True, check=False)


def test_health_row_waits_for_a_data_engine_that_reports_the_commit_late(health_server) -> None:
    handler, url = health_server
    handler.stale_for = 16.0  # longer than the 14 s window of the row this one replaced; the original gate waited 60 s
    proc = _run_health_row(url, "staging")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "data_engine_sha ok: read " in proc.stdout


def test_health_row_fails_when_surface_fails_and_does_not_run_the_data_engine_step(health_server, tmp_path) -> None:
    _, url = health_server
    (tmp_path / "python3").write_text(
        f'#!/bin/sh\ncase "$*" in *infra2_sdk.delivery*) echo "surface stub: failed" >&2; exit 7;; esac\nexec {sys.executable} "$@"\n'
    )
    (tmp_path / "python3").chmod(0o755)
    proc = _run_health_row(url, "staging", first_on_path=tmp_path)
    assert proc.returncode == 7, proc.stdout + proc.stderr
    assert "data_engine_sha" not in proc.stdout + proc.stderr


def test_health_row_skips_the_data_engine_step_in_preview(health_server) -> None:
    handler, url = health_server
    handler.data_engine_git_sha = None
    proc = _run_health_row(url, "preview")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "data_engine_sha" not in proc.stdout


@pytest.mark.parametrize(
    ("reported", "environ", "ok"),
    [
        (_COMMIT.upper(), {"APP_COMMIT_SHA": _COMMIT, "APP_VERSION_REF": "v0.3.66"}, True),
        (_COMMIT, {"APP_COMMIT_SHA": _COMMIT[:7]}, True),
        (_COMMIT, {"APP_COMMIT_SHA": "b" * 40}, False),
        ("v0.3.65", {"APP_COMMIT_SHA": _COMMIT}, False),
        ("unknown", {"APP_COMMIT_SHA": _COMMIT}, False),
        ("", {}, False),
        ("unknown", {}, False),
        (_COMMIT, {}, True),
        (_COMMIT, {"APP_COMMIT_SHA": "v0.3.66", "APP_VERSION_REF": "v0.3.66"}, True),
    ],
)
def test_data_engine_sha_compares_the_reported_commit_with_the_expected_one(
    health_server, reported: str, environ: dict[str, str], ok: bool
) -> None:
    handler, url = health_server
    handler.data_engine_git_sha = reported or None
    argv = ["--url", f"{url}/api/health", "--until", str(time())]
    assert data_engine_sha.main(argv, environ=environ) == (0 if ok else 1)


def test_data_engine_sha_treats_an_unreadable_answer_as_a_failed_read_even_when_no_commit_is_expected(capsys) -> None:
    def broken(_url: str) -> str:
        raise RuntimeError("HTTP 503")

    argv = ["--url", "http://health.invalid/api/health", "--until", str(time())]
    assert data_engine_sha.main(argv, environ={}, get=broken) == 1
    assert "unreadable (RuntimeError: HTTP 503)" in capsys.readouterr().err


def test_data_engine_sha_retries_an_unreadable_answer_until_the_commit_is_reported() -> None:
    answers = iter([RuntimeError("HTTP 503"), "b" * 40, _COMMIT])

    def get(_url: str) -> str:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    argv = ["--url", "http://health.invalid/api/health", "--until", str(time() + 60)]
    assert data_engine_sha.main(argv, environ={"APP_COMMIT_SHA": _COMMIT}, get=get, sleep=lambda _s: None) == 0
