"""Falsifiable unit tests for runtime-hooks.manifest.json and SDK delivery health polling CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from infra2_sdk.delivery import RuntimeHooksManifest

pytestmark = pytest.mark.smoke

_REPO_ROOT = Path(__file__).resolve().parents[3]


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
    manifest = RuntimeHooksManifest.from_file(_REPO_ROOT / "runtime-hooks.manifest.json")
    assert manifest.schema_check is not None
    assert manifest.schema_check.image_repository == "ghcr.io/wangzitian0/truealpha-llm-service"
    assert manifest.schema_check.sql_migrations_dir == "db/migrations"
    by_id = {row.id: row for row in manifest.checks}
    assert by_id["smoke"].resolve_cells() == ("staging.operation", "prod.operation")
    assert by_id["health"].resolve_cells() == ("preview.post", "staging.post", "prod.post", "scheduled_audit")
    assert by_id["nightly_verdicts"].resolve_cells() == ("scheduled_audit",)
    assert "infra2_sdk.delivery poll" in " ".join(by_id["smoke"].argv)
    health_cmd = " ".join(by_id["health"].argv)
    assert "infra2_sdk.delivery surface" in health_cmd
    assert "--expect-status POST:/api/mcp/=401" in health_cmd
    # `surface` checks the standard `git_sha` only: it takes no extra SHA field, and the data engine is not named here.
    assert "--sha" not in health_cmd and "data_engine" not in health_cmd
    assert "--expected-digest" in health_cmd and "--expected-version" in health_cmd
    # The data engine's commit is the App's own fact, checked outside Preview where it is not deployed.
    assert by_id["data_engine_sha"].resolve_cells() == ("staging.post", "prod.post", "scheduled_audit")
    assert "truealpha_tools.nightly_verdicts" in " ".join(by_id["nightly_verdicts"].argv)
    assert by_id["nightly_verdicts"].bootstrap == ""


def _run_data_engine_sha(payload: bytes, **env: str) -> subprocess.CompletedProcess[str]:
    """Run the manifest row `data_engine_sha` once (window 0) against a stub health answer."""

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200 if self.path == "/api/health" else 404)
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: object) -> None:
            return None

    manifest = RuntimeHooksManifest.from_file(_REPO_ROOT / "runtime-hooks.manifest.json")
    argv = next(row.argv for row in manifest.checks if row.id == "data_engine_sha")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    Thread(target=srv.serve_forever, daemon=True).start()
    try:
        return subprocess.run(
            [sys.executable, *argv[1:-1], "0"],
            env={"APP_URL": f"http://127.0.0.1:{srv.server_port}", "PATH": "/usr/bin:/bin", **env},
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize(
    ("data_engine_git_sha", "env", "passes"),
    [
        ("A" * 40, {"APP_COMMIT_SHA": "a" * 40, "APP_VERSION_REF": "v0.3.66"}, True),
        ("a" * 40, {"APP_COMMIT_SHA": "a" * 7}, True),
        ("a" * 40, {"APP_COMMIT_SHA": "b" * 40}, False),
        ("v0.3.65", {"APP_COMMIT_SHA": "a" * 40}, False),
        ("unknown", {"APP_COMMIT_SHA": "a" * 40}, False),
        ("unknown", {}, False),
        ("a" * 40, {}, True),
    ],
)
def test_data_engine_sha_row_compares_the_health_answer_with_the_expected_commit(
    data_engine_git_sha: str, env: dict[str, str], passes: bool
) -> None:
    proc = _run_data_engine_sha(json.dumps({"status": "healthy", "data_engine_git_sha": data_engine_git_sha}).encode(), **env)
    assert (proc.returncode == 0) is passes, proc.stderr


def test_data_engine_sha_row_fails_when_the_health_answer_has_no_field() -> None:
    proc = _run_data_engine_sha(b'{"status":"healthy"}', APP_COMMIT_SHA="a" * 40)
    assert proc.returncode != 0
