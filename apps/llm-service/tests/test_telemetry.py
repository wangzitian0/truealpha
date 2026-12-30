"""llm-service exports OTLP telemetry to infra2's shared SigNoz (#1034).

Asserted through the deployed entrypoint, `llm_service.main`, imported in a fresh interpreter the
way uvicorn imports it: a test that built providers by hand would prove the settings and still
pass if `main` never called `init_service`. The decisive test points a real import of the app at
a localhost OTLP receiver and reads back what arrived: the server span of a real request, a metric
batch, and an ERROR log record, each under the identity infra2's deploy renders. The service name is whatever `OTEL_SERVICE_NAME` says (infra2 issues
`truealpha-app` for this stack); nothing in the app names it.
"""

from __future__ import annotations

import json

import pytest
from truealpha_runtime.testing import OtlpCollectorStub, run_python_probe

pytestmark = pytest.mark.smoke

IAC_REF = "0123456789abcdef0123456789abcdef01234567"
IDENTITY = {
    "deployment.environment.name": "staging",
    "infra.service.id": "truealpha/app",
    "service.version": "v1.2.3",
    "infra.iac.ref": IAC_REF,
}


def _attributes(deployment_environment: str) -> str:
    issued = {**IDENTITY, "deployment.environment.name": deployment_environment}
    return ",".join(f"{key}={value}" for key, value in issued.items())


DEPLOYED = {
    "OTEL_SERVICE_NAME": "truealpha-app",
    "ENVIRONMENT": "staging",
    "OTEL_RESOURCE_ATTRIBUTES": _attributes(IDENTITY["deployment.environment.name"]),
}

STATE_PROBE = """
import json, logging
from llm_service import main
from opentelemetry import trace
from opentelemetry.instrumentation.logging.handler import LoggingHandler

provider = trace.get_tracer_provider()
resource = getattr(provider, "resource", None)
print(json.dumps({
    "contrib_instrumented": bool(getattr(main.app, "_is_instrumented_by_opentelemetry", False)),
    "sdk_provider": hasattr(provider, "resource"),
    "service_name": resource.attributes.get("service.name") if resource else None,
    "otlp_log_handlers": sum(isinstance(h, LoggingHandler) for h in logging.getLogger().handlers),
}))
"""

EXPORT_PROBE = """
import logging
from fastapi.testclient import TestClient
from llm_service import main
from opentelemetry import _logs, metrics, trace

# /mcp answers 307 from the app's own route: a real request through the instrumented stack that
# needs no database.
client = TestClient(main.app, follow_redirects=False)
r_mcp = client.get("/mcp", headers={"X-Request-ID": "req-probe-1"})
assert r_mcp.status_code == 307
assert r_mcp.headers["X-Request-ID"] == "req-probe-1"
# The probe path (#1660): answered with X-Request-ID, and absent from spans and metrics.
r_health = client.get("/health")
assert r_health.status_code in (200, 503) and r_health.headers["X-Request-ID"]
logging.getLogger("llm_service.probe").error("llm-service probe failure")
trace.get_tracer_provider().force_flush()
metrics.get_meter_provider().force_flush()
_logs.get_logger_provider().force_flush()
"""


def _probe_state(stdout: str) -> dict[str, object]:
    return next(json.loads(line) for line in stdout.splitlines() if '"contrib_instrumented"' in line)


def test_without_an_endpoint_the_app_imports_with_telemetry_off() -> None:
    result = run_python_probe(STATE_PROBE, {})
    assert result.returncode == 0, result.stderr
    assert _probe_state(result.stdout) == {
        "contrib_instrumented": False,
        "sdk_provider": False,
        "service_name": None,
        "otlp_log_handlers": 0,
    }


@pytest.mark.parametrize("deployment_environment", ["staging", "pr-12", "branch-main", "canary-preview"])
def test_with_an_endpoint_and_the_rendered_identity_the_app_exports_without_the_contrib_instrumentor(
    deployment_environment: str,
) -> None:
    """Preview stacks run with `ENVIRONMENT=staging` and carry their own alias as the issued name.
    No contrib instrumentor is attached (#1660): it would replace the stable HTTP metric."""
    environ = {
        **DEPLOYED,
        "ENVIRONMENT": "staging",
        "OTEL_RESOURCE_ATTRIBUTES": _attributes(deployment_environment),
    }
    with OtlpCollectorStub() as collector:
        result = run_python_probe(STATE_PROBE, {**environ, "OTEL_EXPORTER_OTLP_ENDPOINT": collector.endpoint})
    assert result.returncode == 0, result.stderr
    state = _probe_state(result.stdout)
    assert state == {
        "contrib_instrumented": False,
        "sdk_provider": True,
        "service_name": "truealpha-app",
        "otlp_log_handlers": 1,
    }


def test_with_an_endpoint_and_no_issued_identity_falls_back_to_app_service_name() -> None:
    environ = {"ENVIRONMENT": "staging"}
    with OtlpCollectorStub() as collector:
        result = run_python_probe(STATE_PROBE, {**environ, "OTEL_EXPORTER_OTLP_ENDPOINT": collector.endpoint})
    assert result.returncode == 0, result.stderr
    state = _probe_state(result.stdout)
    assert state["sdk_provider"] is True
    assert state["service_name"] == "truealpha-llm-service"


def test_a_request_and_an_error_log_reach_the_collector_under_the_rendered_identity() -> None:
    """On the wire, in the shape infra2's preview compose renders: staging behaviour, own alias."""
    preview = {**DEPLOYED, "ENVIRONMENT": "staging", "OTEL_RESOURCE_ATTRIBUTES": _attributes("pr-12")}
    with OtlpCollectorStub() as collector:
        result = run_python_probe(EXPORT_PROBE, {**preview, "OTEL_EXPORTER_OTLP_ENDPOINT": collector.endpoint})
    assert result.returncode == 0, result.stderr

    assert any("/mcp" in name for name in collector.span_names()), collector.span_names()
    # The stable HTTP server metric of FastAPI itself (#1660): seconds, with the route and the
    # status code as labels. The legacy `http.server.duration` (milliseconds) of the contrib
    # instrumentor must not appear: infra2's alert rules read one convention.
    series = collector.metric_series()
    durations = [(unit, attributes) for name, unit, attributes in series if name == "http.server.request.duration"]
    assert durations, sorted({name for name, _unit, _attributes in series})
    assert {unit for unit, _ in durations} == {"s"}
    assert any(
        attributes.get("http.route") == "/mcp" and attributes.get("http.response.status_code") == "307"
        for _unit, attributes in durations
    ), durations
    legacy = sorted({name for name, _unit, _attributes in series if name.startswith("http.server.duration")})
    assert legacy == [], legacy
    # The heartbeat (#1660): a series that exists without a request, for the "no telemetry" alert.
    uptime = [(unit, attributes) for name, unit, attributes in series if name == "process.uptime"]
    assert uptime and {unit for unit, _ in uptime} == {"s"}, sorted({name for name, _u, _a in series})
    # Probe paths are excluded from FastAPI's telemetry: no span and no latency sample for them.
    probe_routes = {"/health"}
    assert not [name for name in collector.span_names() if any(route in name for route in probe_routes)]
    assert not [attributes for _unit, attributes in durations if attributes.get("http.route") in probe_routes]
    assert "llm-service probe failure" in collector.log_bodies()
    json_lines = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    probe_logs = [entry for entry in json_lines if entry.get("message") == "llm-service probe failure"]
    assert probe_logs and probe_logs[-1]["service.name"] == "truealpha-app"
    expected = {**IDENTITY, "deployment.environment.name": "pr-12", "service.name": "truealpha-app"}
    for signal in ("traces", "metrics", "logs"):
        resources = collector.resources(signal)
        assert resources, f"no {signal} reached the collector"
        for attributes in resources:
            for key, value in expected.items():
                assert attributes.get(key) == value, f"{signal}: {key} is {attributes.get(key)!r}"


METRIC_PROBE = """
from infra2_sdk.telemetry import Telemetry
from opentelemetry import metrics

tel = Telemetry.init("truealpha")
meter = metrics.get_meter("probe")
meter.create_histogram("demo.duration", unit="s").record(0.25, {"http.route": "/x", "http.response.status_code": 307})
meter.create_counter("demo.count", unit="1").add(3, {"outcome": "ok"})
tel.force_flush()
"""


def test_the_collector_stub_reads_the_name_unit_and_attributes_of_each_metric_point() -> None:
    """`OtlpCollectorStub.metric_series` backs the HTTP metric assertion above (#1660): a name,
    a unit or a label that it misreports would let a wrong metric pass."""
    with OtlpCollectorStub() as collector:
        result = run_python_probe(METRIC_PROBE, {**DEPLOYED, "OTEL_EXPORTER_OTLP_ENDPOINT": collector.endpoint})
    assert result.returncode == 0, result.stderr
    series = collector.metric_series()
    assert ("demo.duration", "s", {"http.route": "/x", "http.response.status_code": "307"}) in series
    assert ("demo.count", "1", {"outcome": "ok"}) in series


def test_login_emits_openpanel_track_event_and_noop_when_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from fastapi.testclient import TestClient
    from infra2_sdk.analytics import track_event
    from llm_service.api.v1 import auth as auth_api
    from llm_service.main import app

    monkeypatch.delenv("OPENPANEL_CLIENT_ID", raising=False)
    monkeypatch.delenv("OPENPANEL_API_URL", raising=False)
    assert track_event("auth_login", {"principal_kind": "member"}) is False

    seen: list[tuple[str, dict[str, object] | None, str | None, tuple[str, ...]]] = []
    monkeypatch.setattr(
        auth_api,
        "authenticate_login",
        lambda **_kw: (SimpleNamespace(principal_id="p-1", tenant_id="t-1", principal_kind="member"), "tok-1"),
    )
    monkeypatch.setattr(
        auth_api,
        "track_event",
        lambda name, props=None, *, profile_id=None, sensitive_keys=(), **_kw: (
            seen.append((name, dict(props or {}), profile_id, tuple(sensitive_keys))) or True
        ),
    )
    resp = TestClient(app).post("/api/v1/auth/login", json={"email": "u@example.com", "password": "pw"})
    assert resp.status_code == 200
    expected_sensitive = (
        "amount",
        "balance",
        "account_number",
        "acct",
        "iban",
        "card_number",
        "ssn",
        "phone",
    )
    assert seen == [("auth_login", {"principal_kind": "member"}, "p-1", expected_sensitive)]

    # Verify infra2_sdk.analytics.track_event drops every declared sensitive key before posting.
    from infra2_sdk import analytics as sdk_analytics

    posted: list[dict[str, object]] = []
    monkeypatch.setattr(
        sdk_analytics,
        "_post_openpanel_event",
        lambda _endpoint, _cid, payload, _timeout: posted.append(payload) or True,
    )
    ok = track_event(
        "auth_login",
        {
            "principal_kind": "member",
            "amount": 100,
            "balance": 500,
            "account_number": "12345",
            "acct": "999",
            "iban": "DE89370400440532013000",
            "card_number": "4111",
            "ssn": "000-00-0000",
            "phone": "555-0100",
        },
        profile_id="p-1",
        client_id="cid-test",
        api_url="https://openpanel.example.test",
        sensitive_keys=expected_sensitive,
        background=False,
    )
    assert ok is True
    assert len(posted) == 1
    props = posted[0]["payload"]["properties"]  # type: ignore[index]
    assert props["principal_kind"] == "member"
    for key in expected_sensitive:
        assert key not in props, f"expected sensitive key {key!r} to be stripped"


def test_async_deps_generator_propagates_bind_log_context_into_sync_routes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import logging

    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient
    from infra2_sdk.telemetry import Telemetry
    from llm_service.api.v1 import _deps
    from llm_service.services import auth_service
    from truealpha_runtime.access import PrincipalKind

    root_logger = logging.getLogger()
    saved_handlers = list(root_logger.handlers)
    saved_level = root_logger.level
    mini = FastAPI()

    @mini.get("/sync-route")
    def _sync_route(_principal: object = Depends(_deps.require_principal)) -> dict[str, bool]:
        logging.getLogger("llm_service.test_ctx").info("inside sync route")
        return {"ok": True}

    monkeypatch.setattr(
        auth_service,
        "resolve_principal_from_token",
        lambda *_a, **_kw: auth_service.PrincipalRecord(
            principal_id="principal:ctx-test",
            tenant_id="tenant:ctx-test",
            principal_kind=PrincipalKind.MEMBER,
        ),
    )
    Telemetry.init("truealpha.test", log_level=logging.INFO)
    capsys.readouterr()
    try:
        resp = TestClient(mini).get("/sync-route", headers={"Authorization": "Bearer tok"})
        assert resp.status_code == 200
        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
        matched = [entry for entry in lines if entry.get("message") == "inside sync route"]
        assert len(matched) == 1
        assert matched[0]["principal_id"] == "principal:ctx-test"
        assert matched[0]["tenant_id"] == "tenant:ctx-test"
        assert matched[0]["principal_kind"] == "member"
    finally:
        root_logger.handlers[:] = saved_handlers
        root_logger.setLevel(saved_level)
