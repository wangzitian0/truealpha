"""Focused unit tests for prod_surface read-only post-deploy check."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer

import httpx
import pytest
from truealpha_tools import prod_surface
from truealpha_tools.prod_surface import default_http_get, main, verify_prod_surface

pytestmark = pytest.mark.gate


def _healthy_payload(**overrides: object) -> str:
    payload: dict[str, object] = {
        "status": "healthy",
        "version": "v0.3.8",
        "git_sha": "v0.3.8",
        "data_engine_git_sha": "v0.3.8",
        "governed_pointers": [{"universe_id": "topt", "freshness": "fresh", "availability": "available"}],
    }
    payload.update(overrides)
    return json.dumps(payload)


def _fake_http(responses: dict[str, tuple[int, str]]):
    def _get(url: str) -> tuple[int, str]:
        return responses[url]

    return _get


def test_prod_surface_passes_on_valid_health_and_web_routes() -> None:
    base = "https://truealpha.club"
    getter = _fake_http(
        {
            f"{base}/api/health": (200, _healthy_payload()),
            f"{base}/": (200, "<html></html>"),
            f"{base}/login": (200, "<html>Sign in</html>"),
        }
    )
    assert verify_prod_surface(base, version_ref="v0.3.8", http_get=getter) == []


def test_prod_surface_allows_local_version_ref_without_matching_release_tag() -> None:
    base = "https://truealpha.club"
    getter = _fake_http(
        {
            f"{base}/api/health": (
                200,
                _healthy_payload(version="local", git_sha="unknown", data_engine_git_sha="abc1234"),
            ),
            f"{base}/": (200, "<html></html>"),
            f"{base}/login": (200, "<html></html>"),
        }
    )
    assert verify_prod_surface(base, version_ref="local", http_get=getter) == []


@pytest.mark.parametrize("de_sha", ["", None, "unknown"])
def test_prod_surface_fails_closed_on_missing_or_unknown_data_engine_git_sha(de_sha: object) -> None:
    base = "https://truealpha.club"
    getter = _fake_http(
        {
            f"{base}/api/health": (200, _healthy_payload(data_engine_git_sha=de_sha)),
            f"{base}/": (200, "<html></html>"),
            f"{base}/login": (200, "<html></html>"),
        }
    )
    problems = verify_prod_surface(base, version_ref="v0.3.8", http_get=getter)
    assert any("data_engine_git_sha" in p for p in problems), problems


def test_prod_surface_fails_closed_on_mismatched_data_engine_tag() -> None:
    base = "https://truealpha.club"
    getter = _fake_http(
        {
            f"{base}/api/health": (200, _healthy_payload(data_engine_git_sha="v0.3.7")),
            f"{base}/": (200, "<html></html>"),
            f"{base}/login": (200, "<html></html>"),
        }
    )
    problems = verify_prod_surface(base, version_ref="v0.3.8", http_get=getter)
    assert any("data_engine_git_sha" in p for p in problems), problems


def test_prod_surface_fails_closed_on_degraded_http_200_health() -> None:
    base = "https://truealpha.club"
    getter = _fake_http(
        {
            f"{base}/api/health": (200, _healthy_payload(status="degraded", reasons=["database: failed"])),
            f"{base}/": (200, "<html></html>"),
            f"{base}/login": (200, "<html></html>"),
        }
    )
    problems = verify_prod_surface(base, version_ref="v0.3.8", http_get=getter)
    assert any("status='degraded'" in p and "database: failed" in p for p in problems), problems


@pytest.mark.parametrize("pointers", [[], "unknown", None, {}])
def test_prod_surface_fails_closed_on_empty_or_invalid_governed_pointers(pointers: object) -> None:
    base = "https://truealpha.club"
    getter = _fake_http(
        {
            f"{base}/api/health": (200, _healthy_payload(governed_pointers=pointers)),
            f"{base}/": (200, "<html></html>"),
            f"{base}/login": (200, "<html></html>"),
        }
    )
    problems = verify_prod_surface(base, version_ref="v0.3.8", http_get=getter)
    assert any("governed_pointers" in p for p in problems), problems


def test_prod_surface_fails_closed_on_version_mismatch() -> None:
    base = "https://truealpha.club"
    getter = _fake_http(
        {
            f"{base}/api/health": (200, _healthy_payload(version="v0.3.7", git_sha="v0.3.7")),
            f"{base}/": (200, "<html></html>"),
            f"{base}/login": (200, "<html></html>"),
        }
    )
    problems = verify_prod_surface(base, version_ref="v0.3.8", http_get=getter)
    assert any("APP_VERSION_REF" in p for p in problems), problems


@pytest.mark.parametrize("failing_path", ["/", "/login"])
def test_prod_surface_fails_closed_on_non_200_web_route(failing_path: str) -> None:
    base = "https://truealpha.club"
    responses = {
        f"{base}/api/health": (200, _healthy_payload()),
        f"{base}/": (200, "<html></html>"),
        f"{base}/login": (200, "<html></html>"),
    }
    responses[f"{base}{failing_path}"] = (502, "Bad Gateway")
    problems = verify_prod_surface(base, version_ref="v0.3.8", http_get=_fake_http(responses))
    assert any(failing_path in p and "502" in p for p in problems), problems


def test_prod_surface_default_urllib_follows_root_redirect_to_login(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("TA_EMAIL", raising=False)
    monkeypatch.delenv("TA_PASSWORD", raising=False)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: object) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/api/health":
                body = _healthy_payload().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/":
                self.send_response(307)
                self.send_header("Location", "/login")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/login":
                body = b"<html>Sign in</html>"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        assert main(["--app-url", base, "--version-ref", "v0.3.8"]) == 0
        assert default_http_get()(f"{base}/") == (200, "<html>Sign in</html>")
    finally:
        server.shutdown()
        server.server_close()


def test_prod_surface_sends_audit_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MCP_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("TA_EMAIL", raising=False)
    monkeypatch.delenv("TA_PASSWORD", raising=False)
    seen: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: object) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            seen.append((self.path, self.headers.get("User-Agent", "")))
            if self.path == "/api/health":
                body = _healthy_payload(version="v0.3.17", git_sha="v0.3.17", data_engine_git_sha="v0.3.17").encode(
                    "utf-8"
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = b"<html>ok</html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        rc_ps = main(["--app-url", f"http://127.0.0.1:{server.server_port}", "--version-ref", "v0.3.17"])
        assert rc_ps == 0
        assert seen
        assert all(ua == "truealpha-ops-audit/1.0" for _, ua in seen)
    finally:
        server.shutdown()
        server.server_close()


def test_prod_surface_retries_stale_data_engine_git_sha_until_converged() -> None:
    base = "https://truealpha.club"
    clock = [0.0]
    sleeps: list[float] = []
    health_calls = 0

    def _sleep(sec: float) -> None:
        sleeps.append(sec)
        clock[0] += sec

    def _get(url: str) -> tuple[int, str]:
        nonlocal health_calls
        if url == f"{base}/api/health":
            health_calls += 1
            de_sha = "v0.3.26" if health_calls < 3 else "v0.3.28"
            return 200, _healthy_payload(version="v0.3.28", git_sha="v0.3.28", data_engine_git_sha=de_sha)
        return 200, "<html></html>"

    problems = verify_prod_surface(
        base,
        version_ref="v0.3.28",
        http_get=_get,
        retry_timeout_seconds=10.0,
        retry_interval_seconds=3.0,
        sleep_fn=_sleep,
        now_fn=lambda: clock[0],
    )
    assert problems == []
    assert health_calls == 3
    assert sleeps == [3.0, 3.0]


def test_prod_surface_fails_closed_after_retry_timeout_on_persistent_mismatch() -> None:
    base = "https://truealpha.club"
    clock = [0.0]
    sleeps: list[float] = []

    def _sleep(sec: float) -> None:
        sleeps.append(sec)
        clock[0] += sec

    getter = _fake_http(
        {
            f"{base}/api/health": (
                200,
                _healthy_payload(version="v0.3.28", git_sha="v0.3.28", data_engine_git_sha="v0.3.26"),
            ),
            f"{base}/": (200, "<html></html>"),
            f"{base}/login": (200, "<html></html>"),
        }
    )
    problems = verify_prod_surface(
        base,
        version_ref="v0.3.28",
        http_get=getter,
        retry_timeout_seconds=5.0,
        retry_interval_seconds=3.0,
        sleep_fn=_sleep,
        now_fn=lambda: clock[0],
    )
    assert any("data_engine_git_sha='v0.3.26'" in p for p in problems), problems
    assert sleeps == [3.0, 2.0]


def test_prod_surface_default_retry_window_covers_measured_data_engine_convergence() -> None:
    """PROD v3.2.81 (2026-11-30): the data engine served the new sha 50 to 85 s after deploy."""
    from truealpha_tools.prod_surface import DEFAULT_RETRY_TIMEOUT_SECONDS

    base = "https://truealpha.club"
    clock = [0.0]

    def _sleep(sec: float) -> None:
        clock[0] += sec

    def _get(url: str) -> tuple[int, str]:
        if url == f"{base}/api/health":
            de_sha = "v0.3.32" if clock[0] >= 85.0 else "v0.3.28"
            return 200, _healthy_payload(version="v0.3.32", git_sha="v0.3.32", data_engine_git_sha=de_sha)
        return 200, "<html></html>"

    assert DEFAULT_RETRY_TIMEOUT_SECONDS >= 120.0
    problems = verify_prod_surface(
        base,
        version_ref="v0.3.32",
        http_get=_get,
        retry_timeout_seconds=DEFAULT_RETRY_TIMEOUT_SECONDS,
        sleep_fn=_sleep,
        now_fn=lambda: clock[0],
    )
    assert problems == []


def test_prod_surface_cli_default_uses_the_shared_retry_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from truealpha_tools import prod_surface

    seen: dict[str, float] = {}

    def _verify(app_url: str, **kwargs: object) -> list[str]:
        seen["timeout"] = float(kwargs["retry_timeout_seconds"])  # type: ignore[arg-type]
        return []

    monkeypatch.setattr(prod_surface, "verify_prod_surface", _verify)
    assert prod_surface.main(["--app-url", "https://truealpha.club"]) == 0
    assert seen["timeout"] == prod_surface.DEFAULT_RETRY_TIMEOUT_SECONDS


def test_prod_surface_accepts_boot_persisted_sha_immediately_without_sleeping() -> None:
    """When boot heartbeat already persisted the SHA, the first poll passes with zero wait (#1982)."""
    base = "https://truealpha.club"
    sleeps: list[float] = []
    getter = _fake_http(
        {
            f"{base}/api/health": (
                200,
                _healthy_payload(version="abc1234", git_sha="abc1234567", data_engine_git_sha="abc1234567"),
            ),
            f"{base}/": (200, "<html></html>"),
            f"{base}/login": (200, "<html></html>"),
        }
    )
    problems = verify_prod_surface(
        base,
        version_ref="abc1234",
        http_get=getter,
        retry_timeout_seconds=150.0,
        sleep_fn=sleeps.append,
    )
    assert problems == []
    assert sleeps == []


def test_prod_surface_check_auth_mcp_requires_credentials() -> None:
    base = "https://truealpha.club"
    getter = _fake_http(
        {
            f"{base}/api/health": (200, _healthy_payload()),
            f"{base}/": (200, "<html></html>"),
            f"{base}/login": (200, "<html></html>"),
        }
    )
    problems = verify_prod_surface(base, version_ref="v0.3.8", http_get=getter, check_auth_mcp=True)
    assert any("TA_EMAIL and TA_PASSWORD are required" in p for p in problems), problems


def test_prod_surface_verifies_api_login_and_mcp_initialize_via_http(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_auth_bodies: list[dict[str, object]] = []
    seen_mcp_calls: list[tuple[str, str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: object) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/api/health":
                body = _healthy_payload().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/v1/auth/session":
                authed = "truealpha_session=tok123" in (self.headers.get("Cookie") or "")
                body = json.dumps({"authenticated": authed}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = b"<html>ok</html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            if self.path == "/api/v1/auth/login":
                payload = json.loads(raw.decode("utf-8"))
                seen_auth_bodies.append(payload)
                if payload.get("email") == "ops@example.com" and payload.get("password") == "secret-pw":
                    body = json.dumps(
                        {
                            "ok": True,
                            "principal_id": "principal:ops",
                            "tenant_id": "t1",
                            "principal_kind": "administrator",
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Set-Cookie", "truealpha_session=tok123; HttpOnly; Path=/")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path == "/api/mcp/":
                authz = self.headers.get("Authorization", "")
                session_hdr = self.headers.get("mcp-session-id", "")
                rpc = json.loads(raw.decode("utf-8"))
                method = str(rpc.get("method", ""))
                seen_mcp_calls.append((method, authz, session_hdr))
                if authz != "Bearer mcp-secret-123":
                    body = json.dumps({"error": "invalid_token"}).encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if method == "initialize":
                    body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}).encode(
                        "utf-8"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("mcp-session-id", "sess-1")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if method == "notifications/initialized":
                    assert session_hdr == "sess-1"
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "tools/list":
                    assert session_hdr == "sess-1"
                    sse_payload = json.dumps(
                        {"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": "strategy_rankings"}]}}
                    )
                    body = f"event: message\ndata: {sse_payload}\n\n".encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setenv("TA_EMAIL", "ops@example.com")
        monkeypatch.setenv("TA_PASSWORD", "secret-pw")
        monkeypatch.setenv("MCP_BEARER_TOKEN", "mcp-secret-123")
        assert main(["--app-url", base, "--version-ref", "v0.3.8"]) == 0
        assert seen_auth_bodies == [{"email": "ops@example.com", "password": "secret-pw"}]
        assert seen_mcp_calls == [
            ("initialize", "", ""),
            ("initialize", "Bearer mcp-secret-123", ""),
            ("notifications/initialized", "Bearer mcp-secret-123", "sess-1"),
            ("tools/list", "Bearer mcp-secret-123", "sess-1"),
        ]
    finally:
        server.shutdown()
        server.server_close()


def test_prod_surface_fails_closed_when_mcp_open_or_login_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    base = "https://truealpha.club"
    getter = _fake_http(
        {
            f"{base}/api/health": (200, _healthy_payload()),
            f"{base}/": (200, "<html></html>"),
            f"{base}/login": (200, "<html></html>"),
        }
    )

    def _bad_requester(
        method: str, url: str, headers: dict[str, str], _body: bytes | None
    ) -> tuple[int, dict[str, str], str]:
        if url.endswith("/api/v1/auth/login"):
            return 401, {}, '{"detail":"invalid_credentials"}'
        if url.endswith("/api/mcp/"):
            return 200, {}, '{"result":{"protocolVersion":"2025-06-18"}}'
        raise AssertionError(f"unexpected request {method} {url} {headers}")

    problems = verify_prod_surface(
        base,
        version_ref="v0.3.8",
        http_get=getter,
        auth_email="ops@example.com",
        auth_password="super-secret-password",
        http_request=_bad_requester,
    )
    assert any("/api/v1/auth/login returned HTTP 401" in p for p in problems), problems
    assert any("unauthenticated initialize returned HTTP 200" in p for p in problems), problems
    assert all("super-secret-password" not in p for p in problems), problems
    assert capsys.readouterr().err == ""


def test_prod_surface_ends_by_its_hard_end_when_redirect_hops_answer_slowly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each hop answers 0.25 s inside the HTTP timeout and `/` redirects twice (#1977)."""
    monkeypatch.delenv("MCP_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("TA_EMAIL", raising=False)
    monkeypatch.delenv("TA_PASSWORD", raising=False)
    base = "https://app.invalid"
    hop_seconds = prod_surface.HTTP_TIMEOUT_SECONDS - 0.25
    clock = [0.0]
    requests: list[tuple[float, float, str]] = []
    routes = {
        f"{base}/api/health": (200, "", _healthy_payload(data_engine_git_sha="v0.3.7")),
        f"{base}/": (307, "/en", ""),
        f"{base}/en": (307, "/en/login", ""),
        f"{base}/en/login": (503, "", "starting"),
        f"{base}/login": (503, "", "starting"),
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        timeout_ext = request.extensions.get("timeout") or {}
        timeout = float(timeout_ext.get("read", prod_surface.HTTP_TIMEOUT_SECONDS))
        requests.append((clock[0], timeout, url))
        if timeout < hop_seconds:
            clock[0] += timeout
            raise httpx.ReadTimeout("timed out", request=request)
        clock[0] += hop_seconds
        status, location, body = routes[url]
        headers = {"Location": location} if location else {}
        return httpx.Response(status, headers=headers, text=body)

    def _sleep(seconds: float) -> None:
        clock[0] += seconds

    orig_create = prod_surface.create_http_client
    monkeypatch.setattr(
        prod_surface,
        "create_http_client",
        lambda **kwargs: orig_create(transport=httpx.MockTransport(_handler), **kwargs),
    )
    monkeypatch.setattr(
        prod_surface,
        "verify_prod_surface",
        partial(verify_prod_surface, sleep_fn=_sleep, now_fn=lambda: clock[0]),
    )
    rc = main(["--app-url", base, "--version-ref", "v0.3.8"])

    hard_end = prod_surface.hard_end_seconds(prod_surface.DEFAULT_RETRY_TIMEOUT_SECONDS)
    assert rc == 1
    assert clock[0] <= hard_end, (clock[0], hard_end)
    assert f"{base}/en/login" in [url for _, _, url in requests], requests
    assert all(start < hard_end and timeout <= hard_end - start for start, timeout, _ in requests), requests
    err = capsys.readouterr().err
    for path in ("/api/health", "/", "/login"):
        assert f"prod_surface check failed: {base}{path} " in err, err


def test_prod_surface_response_timeout_is_a_failed_probe_that_the_poll_retries() -> None:
    """A response timeout raises TimeoutError, not URLError. It must not end the check with a traceback (#1977)."""
    release = threading.Event()
    hang_next_health = [True]
    health_requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: object) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            body = b"<html>ok</html>"
            if self.path == "/api/health":
                health_requests.append(self.path)
                if hang_next_health[0]:
                    hang_next_health[0] = False
                    release.wait(5.0)  # No response comes inside the getter timeout.
                    return
                body = _healthy_payload().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    getter = default_http_get(timeout=0.3)
    try:
        problems = verify_prod_surface(base, version_ref="v0.3.8", http_get=getter)
        assert len(problems) == 1, problems
        assert problems[0].startswith(f"{base}/api/health returned HTTP 0 (") and "timed out" in problems[0], problems

        hang_next_health[0] = True
        problems = verify_prod_surface(
            base,
            version_ref="v0.3.8",
            http_get=getter,
            retry_timeout_seconds=5.0,
            retry_interval_seconds=0.0,
        )
        assert problems == []
        assert len(health_requests) == 3
    finally:
        release.set()
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "location_of",
    [
        lambda _count: "/same",
        lambda count: f"/hop{count}",
    ],
)
def test_prod_surface_getter_stops_a_redirect_loop_at_max_redirects(
    monkeypatch: pytest.MonkeyPatch, location_of: Callable[[int], str]
) -> None:
    """Exceeded max_redirects fails closed as HTTP 0 without hitting an extra late 200 (#1977)."""
    requested: list[str] = []
    permitted_requests = prod_surface.MAX_REDIRECTIONS + 1

    def _handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        if len(requested) > permitted_requests:
            return httpx.Response(200, text="late")
        return httpx.Response(307, headers={"Location": location_of(len(requested))})

    orig_create = prod_surface.create_http_client
    monkeypatch.setattr(
        prod_surface,
        "create_http_client",
        lambda **kwargs: orig_create(transport=httpx.MockTransport(_handler), **kwargs),
    )
    status, body = default_http_get()("https://app.invalid/same")
    assert status == 0 and body
    assert len(requested) == permitted_requests


@pytest.mark.parametrize(
    ("status", "followed"), [(301, True), (302, True), (303, True), (307, True), (308, True), (300, False)]
)
def test_prod_surface_getter_follows_standard_redirect_statuses(
    monkeypatch: pytest.MonkeyPatch, status: int, followed: bool
) -> None:
    base = "https://app.invalid"
    routes = {f"{base}/": (status, "/login", ""), f"{base}/login": (200, "", "ok")}

    def _handler(request: httpx.Request) -> httpx.Response:
        code, loc, text = routes[str(request.url)]
        return httpx.Response(code, headers={"Location": loc} if loc else {}, text=text)

    orig_create = prod_surface.create_http_client
    monkeypatch.setattr(
        prod_surface,
        "create_http_client",
        lambda **kwargs: orig_create(transport=httpx.MockTransport(_handler), **kwargs),
    )
    assert default_http_get()(f"{base}/") == ((200, "ok") if followed else (status, ""))


def test_prod_surface_getter_does_not_request_a_redirect_target_of_another_scheme(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(307, headers={"Location": "ftp://files.invalid/x"})

    orig_create = prod_surface.create_http_client
    monkeypatch.setattr(
        prod_surface,
        "create_http_client",
        lambda **kwargs: orig_create(transport=httpx.MockTransport(_handler), **kwargs),
    )
    status, body = default_http_get()("https://app.invalid/")
    assert status == 0 and "ftp" in body
    assert requested == ["https://app.invalid/"]


def test_prod_surface_check_mcp_unauth_requires_no_credentials_and_emits_heartbeat(
    capsys: pytest.CaptureFixture[str],
) -> None:
    base = "https://truealpha.club"
    clock = [0.0]
    calls = 0

    def _get(url: str) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        if url == f"{base}/api/health" and calls == 1:
            return 503, "starting"
        if url == f"{base}/api/health":
            return 200, _healthy_payload()
        return 200, "<html></html>"

    def _sleep(seconds: float) -> None:
        clock[0] += seconds

    def _req(method: str, url: str, _headers: dict[str, str], _body: bytes | None) -> tuple[int, dict[str, str], str]:
        assert method == "POST" and url == f"{base}/api/mcp/"
        return 401, {}, '{"error":"invalid_token"}'

    problems = verify_prod_surface(
        base,
        version_ref="v0.3.8",
        http_get=_get,
        http_request=_req,
        retry_timeout_seconds=10.0,
        retry_interval_seconds=2.0,
        sleep_fn=_sleep,
        now_fn=lambda: clock[0],
        check_mcp_unauth=True,
    )
    assert problems == []
    out = capsys.readouterr()
    assert "prod_surface: waiting" in out.out
    assert out.err == ""

    open_problems = verify_prod_surface(
        base,
        version_ref="v0.3.8",
        http_get=_get,
        http_request=lambda *_a: (200, {}, "{}"),
        check_mcp_unauth=True,
    )
    assert any("expected 401" in p for p in open_problems)


def test_prod_surface_warns_non_blocking_on_stale_pointers_and_red_verdicts(
    capsys: pytest.CaptureFixture[str],
) -> None:
    base = "https://truealpha.club"
    getter = _fake_http(
        {
            f"{base}/api/health": (
                200,
                _healthy_payload(
                    governed_pointers=[{"universe_id": "topt", "freshness": "stale", "availability": "available"}],
                    nightly_verdicts=[{"check": "canary_pit", "ok": False, "summary": "failed"}],
                ),
            ),
            f"{base}/": (200, "<html></html>"),
            f"{base}/login": (200, "<html></html>"),
        }
    )
    problems = verify_prod_surface(base, version_ref="v0.3.8", http_get=getter)
    assert problems == []
    out = capsys.readouterr().out
    assert "warning: stale governed_pointers (topt)" in out
    assert "warning: red nightly_verdicts (canary_pit)" in out


def test_prod_surface_check_mcp_unauth_uses_explicit_token_and_fails_on_empty_tools() -> None:
    base = "https://truealpha.club"
    getter = _fake_http(
        {
            f"{base}/api/health": (200, _healthy_payload()),
            f"{base}/": (200, "<html></html>"),
            f"{base}/login": (200, "<html></html>"),
        }
    )
    seen: list[str] = []

    def _req(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, dict[str, str], str]:
        assert method == "POST" and url == f"{base}/api/mcp/"
        rpc = json.loads((body or b"{}").decode("utf-8"))
        rpc_method = str(rpc.get("method", ""))
        seen.append(rpc_method)
        if not headers.get("Authorization"):
            return 401, {}, '{"error":"invalid_token"}'
        if rpc_method == "initialize":
            return 200, {"mcp-session-id": "s-42"}, '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18"}}'
        if rpc_method == "notifications/initialized":
            return 202, {}, ""
        if rpc_method == "tools/list":
            return 200, {}, '{"jsonrpc":"2.0","id":2,"result":{"tools":[]}}'
        raise AssertionError(f"unexpected method {rpc_method}")

    problems = verify_prod_surface(
        base,
        version_ref="v0.3.8",
        http_get=getter,
        http_request=_req,
        mcp_token="explicit-tok",
        check_mcp_unauth=True,
    )
    assert seen == ["initialize", "initialize", "notifications/initialized", "tools/list"]
    assert any("tools/list returned empty or invalid tools payload" in p for p in problems), problems


def test_prod_surface_skip_mcp_unauth_still_runs_authenticated_mcp_with_token() -> None:
    base = "https://truealpha.club"
    getter = _fake_http(
        {
            f"{base}/api/health": (200, _healthy_payload()),
            f"{base}/": (200, "<html></html>"),
            f"{base}/login": (200, "<html></html>"),
        }
    )
    seen: list[tuple[str, str]] = []

    def _req(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, dict[str, str], str]:
        if url.endswith("/api/v1/auth/login"):
            return 200, {}, '{"ok":true,"principal_id":"p1"}'
        assert method == "POST" and url == f"{base}/api/mcp/"
        rpc = json.loads((body or b"{}").decode("utf-8"))
        rpc_method = str(rpc.get("method", ""))
        authz = headers.get("Authorization", "")
        seen.append((rpc_method, authz))
        assert authz == "Bearer tok-only"
        if rpc_method == "initialize":
            return 200, {"mcp-session-id": "s-1"}, '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18"}}'
        if rpc_method == "notifications/initialized":
            return 202, {}, ""
        if rpc_method == "tools/list":
            return 200, {}, '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"ok"}]}}'
        raise AssertionError(f"unexpected {rpc_method}")

    # With TA_* present and skip_mcp_unauth=True, unauth MCP 401 is skipped while auth MCP runs.
    seen.clear()
    assert (
        verify_prod_surface(
            base,
            version_ref="v0.3.8",
            http_get=getter,
            http_request=_req,
            auth_email="ops@example.com",
            auth_password="pw",
            mcp_token="tok-only",
            skip_mcp_unauth=True,
        )
        == []
    )
    assert seen == [
        ("initialize", "Bearer tok-only"),
        ("notifications/initialized", "Bearer tok-only"),
        ("tools/list", "Bearer tok-only"),
    ]

    # Without TA_* and with skip_mcp_unauth=True + mcp_token, authenticated MCP still runs.
    seen.clear()
    assert (
        verify_prod_surface(
            base,
            version_ref="v0.3.8",
            http_get=getter,
            http_request=_req,
            mcp_token="tok-only",
            skip_mcp_unauth=True,
        )
        == []
    )
    assert seen == [
        ("initialize", "Bearer tok-only"),
        ("notifications/initialized", "Bearer tok-only"),
        ("tools/list", "Bearer tok-only"),
    ]

    # With skip_mcp_unauth=True and no token, zero MCP requests are sent.
    seen.clear()
    assert (
        verify_prod_surface(
            base,
            version_ref="v0.3.8",
            http_get=getter,
            http_request=_req,
            auth_email="ops@example.com",
            auth_password="pw",
            skip_mcp_unauth=True,
        )
        == []
    )
    assert seen == []

    with pytest.raises(ValueError, match="mutually exclusive"):
        verify_prod_surface(base, check_mcp_unauth=True, skip_mcp_unauth=True)


def test_verify_prod_surface_accepts_v_release_tag_40_hex_sha_and_skip_health_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Release tags v* match version_ref alongside 40-hex git_sha, and --skip-health-identity skips /api/health."""
    from truealpha_tools import prod_surface

    base = "https://truealpha.example.com"
    sha40 = "a1b2c3d4" * 5
    overrides: dict[str, object] = {
        "version": "v0.3.63",
        "git_sha": sha40,
        "data_engine_git_sha": sha40,
    }
    seen_urls: list[str] = []

    def _get(url: str) -> tuple[int, str]:
        seen_urls.append(url)
        if url == f"{base}/api/health":
            return 200, _healthy_payload(**overrides)
        if url == f"{base}/login":
            return 200, "<html>Sign in</html>"
        return 200, "<html></html>"

    def _req(
        url: str,
        method: str,
        body: bytes,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, dict[str, str], bytes]:
        raise AssertionError(f"Unexpected authenticated request to {url}")

    assert (
        verify_prod_surface(
            base,
            version_ref="v0.3.63",
            http_get=_get,
            http_request=_req,
            skip_mcp_unauth=True,
        )
        == []
    )
    assert f"{base}/api/health" in seen_urls

    # Mismatched data-engine SHA must fail when health identity is enabled.
    overrides["data_engine_git_sha"] = "f" * 40
    mismatches = verify_prod_surface(
        base,
        version_ref="v0.3.63",
        retry_timeout_seconds=0.05,
        http_get=_get,
        http_request=_req,
        skip_mcp_unauth=True,
    )
    assert any("data_engine_git_sha" in msg for msg in mismatches)

    # With skip_health_identity=True, /api/health is still probed for healthy status, ignoring identity fields.
    seen_urls.clear()
    overrides["version"] = "v0.0.0"
    assert (
        verify_prod_surface(
            base,
            version_ref="v0.3.63",
            http_get=_get,
            http_request=_req,
            skip_mcp_unauth=True,
            skip_health_identity=True,
        )
        == []
    )
    assert f"{base}/api/health" in seen_urls

    recorded: dict[str, object] = {}

    def _fake_verify(app_url: str, **kwargs: object) -> list[str]:
        recorded["app_url"] = app_url
        recorded.update(kwargs)
        return []

    monkeypatch.setattr(prod_surface, "verify_prod_surface", _fake_verify)
    assert (
        prod_surface.main(
            [
                "--app-url",
                base,
                "--version-ref",
                "v0.3.63",
                "--skip-mcp-unauth",
                "--skip-health-identity",
            ]
        )
        == 0
    )
    assert recorded["skip_health_identity"] is True
    assert recorded["skip_mcp_unauth"] is True
