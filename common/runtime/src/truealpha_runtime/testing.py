"""Test helpers for tools, isolated databases, and OTLP."""

import copy
import json
import os
import re
import subprocess
import sys
import threading
import warnings
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import psycopg
from truealpha_contracts.models import RawCapture, RawIngestionEnvelope, RawObjectRef
from truealpha_contracts.strategy import LargeModelValueV0Definition, load_live_strategy_corpus

from truealpha_runtime.storage import build_raw_envelope

SeedValue = str | int | bool | None

REQUIRE_RUNTIME_ENV = "TRUEALPHA_REQUIRE_RUNTIME"
REPO_ROOT = Path(__file__).resolve().parents[4]
DB_DIR = REPO_ROOT / "db"


def skip_or_fail(reason: str) -> None:
    import pytest

    if os.environ.get(REQUIRE_RUNTIME_ENV, "").strip().lower() in {"1", "true", "yes", "on"}:
        pytest.fail(f"{REQUIRE_RUNTIME_ENV} is set but: {reason}", pytrace=False)
    pytest.skip(reason)


GATE_MARKER = "_truealpha_db_write_gate_installed"
DB_SKIP_GATE_MARKERS: tuple[str, ...] = (
    "DB-backed test skipped: set CI=true or ALLOW_CLEAR_TEST=1",
    "DB write tests require CI=true or ALLOW_CLEAR_TEST=1",
    "DATABASE_URL must be explicitly provided for DB write tests",
)


def can_write_test_database(environ: Mapping[str, str] = os.environ) -> bool:
    return (
        environ.get("CI", "").strip().lower() in {"1", "true", "yes", "on"}
        or environ.get("ALLOW_CLEAR_TEST", "").strip() == "1"
    )


def db_writes_allowed(environ: Mapping[str, str] = os.environ) -> bool:
    return can_write_test_database(environ) and bool(environ.get("DATABASE_URL", "").strip())


def _deny_db_write(reason: str) -> None:
    warnings.warn(reason, stacklevel=3)
    skip_or_fail(reason)
    raise AssertionError("unreachable: skip_or_fail always raises")


def install_db_write_gate() -> None:
    if getattr(psycopg.connect, GATE_MARKER, False):
        return
    real_connect = psycopg.connect

    def gated_connect(*args: Any, **kwargs: Any) -> Any:
        if db_writes_allowed():
            return real_connect(*args, **kwargs)
        _deny_db_write(f"{DB_SKIP_GATE_MARKERS[0]} and DATABASE_URL to allow database access")

    setattr(gated_connect, GATE_MARKER, True)
    setattr(gated_connect, "_real_connect", real_connect)
    psycopg.connect = gated_connect  # type: ignore[assignment]


def guard_db_write(database_url: str | None = None) -> str:
    if not can_write_test_database():
        _deny_db_write(f"{DB_SKIP_GATE_MARKERS[1]} to protect ambient databases")
    url = (database_url or os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        _deny_db_write(f"{DB_SKIP_GATE_MARKERS[2]} (no default to port 5432)")
    return url


@contextmanager
def open_test_connection(
    database_url: str | None = None,
    *,
    autocommit: bool = False,
    connect_timeout: int = 3,
) -> Iterator[psycopg.Connection[Any]]:
    """Open a guarded test Postgres connection; skip locally when unconfigured, fail when runtime is required."""
    import pytest

    url = guard_db_write(database_url)
    try:
        active = psycopg.connect(url, connect_timeout=connect_timeout, autocommit=autocommit)
    except psycopg.OperationalError as error:
        if database_url or os.environ.get("DATABASE_URL") or os.environ.get(REQUIRE_RUNTIME_ENV):
            pytest.fail(f"configured Postgres is unreachable: {error}", pytrace=False)
        skip_or_fail(f"no local Postgres; CI runs the required integration coverage ({error})")
        return
    try:
        if not autocommit:
            active.execute("select 1")
        yield active
    finally:
        if not autocommit:
            active.rollback()
        active.close()


def apply_migration_chain(
    database_url: str,
    *,
    db_dir: Path = DB_DIR,
    timeout: float = 300,
    check: bool = True,
    psql_command: str | None = None,
) -> str:
    runner = db_dir / "apply_migrations.sh"
    environment = {k: v for k, v in os.environ.items() if k not in {"MIGRATIONS_DATABASE_URL", "TRUEALPHA_PSQL"}}
    environment |= {"DATABASE_URL": database_url, "TRUEALPHA_DB_DIR": str(db_dir)}
    if psql_command is not None:
        environment["TRUEALPHA_PSQL"] = psql_command
    completed = subprocess.run(
        ["sh", str(runner)],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    if check and completed.returncode != 0:
        raise AssertionError(
            f"{runner} exited {completed.returncode}:\n{(completed.stdout + completed.stderr)[-8000:]}"
        )
    return completed.stdout + completed.stderr


class OtlpCollectorStub:
    SIGNALS = {"traces": "/v1/traces", "metrics": "/v1/metrics", "logs": "/v1/logs"}

    def __init__(self) -> None:
        self.requests: list[tuple[str, bytes]] = []
        stub = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                stub.requests.append((self.path, body))
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return None

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> "OtlpCollectorStub":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _decoded(self, signal: str) -> list[Any]:
        from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
        from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

        messages: dict[str, Any] = {
            "traces": ExportTraceServiceRequest,
            "metrics": ExportMetricsServiceRequest,
            "logs": ExportLogsServiceRequest,
        }
        message = messages[signal]
        return [message.FromString(body) for path, body in self.requests if path == self.SIGNALS[signal]]

    def resources(self, signal: str) -> list[dict[str, str]]:
        return [
            {kv.key: kv.value.string_value for kv in resource_group.resource.attributes}
            for request in self._decoded(signal)
            for resource_group in getattr(request, f"resource_{'spans' if signal == 'traces' else signal}")
        ]

    def span_names(self) -> list[str]:
        return [
            span.name
            for request in self._decoded("traces")
            for resource_spans in request.resource_spans
            for scope_spans in resource_spans.scope_spans
            for span in scope_spans.spans
        ]

    def metric_series(self) -> list[tuple[str, str, dict[str, str]]]:
        def text(value: Any) -> str:
            kind = value.WhichOneof("value")
            return str(getattr(value, kind)) if kind else ""

        series: list[tuple[str, str, dict[str, str]]] = []
        for request in self._decoded("metrics"):
            for resource_metrics in request.resource_metrics:
                for scope_metrics in resource_metrics.scope_metrics:
                    for metric in scope_metrics.metrics:
                        if (kind := metric.WhichOneof("data")) is not None:
                            for point in getattr(metric, kind).data_points:
                                series.append(
                                    (metric.name, metric.unit, {kv.key: text(kv.value) for kv in point.attributes})
                                )
        return series

    def log_bodies(self) -> list[str]:
        return [
            record.body.string_value
            for request in self._decoded("logs")
            for resource_logs in request.resource_logs
            for scope_logs in resource_logs.scope_logs
            for record in scope_logs.log_records
        ]


def run_python_probe(
    code: str, environ: Mapping[str, str], *, timeout: float = 120
) -> subprocess.CompletedProcess[str]:
    from infra2_sdk.config import RuntimeEnvKey

    declared = {key.value for key in RuntimeEnvKey}
    scrubbed = {k: v for k, v in os.environ.items() if not k.startswith("OTEL_") and k not in declared}
    return subprocess.run(
        [sys.executable, "-c", code],
        env={**scrubbed, **environ},
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


_SEED_TOKEN = re.compile(
    r"""\s*(?:
        (?P<comment>--[^\n]*)
      | (?P<string>'(?:[^']|'')*')
      | (?P<number>-?\d+)
      | (?P<word>null|true|false)\b
      | (?P<punct>[(),])
    )""",
    re.IGNORECASE | re.VERBOSE,
)


def _seed_literal(kind: str, value: str) -> SeedValue:
    if kind == "string":
        return value[1:-1].replace("''", "'")
    if kind == "number":
        return int(value)
    return None if value.lower() == "null" else value.lower() == "true"


def _read_seed_list(where: str, columns: list[str], body: str) -> tuple[list[dict[str, SeedValue]], int]:
    rows: list[dict[str, SeedValue]] = []
    current: list[SeedValue] | None = None
    position = 0
    while position < len(body) and body[position:].strip():
        token = _SEED_TOKEN.match(body, position)
        if token is None:
            raise ValueError(f"{where}: cannot read the seed near {body[position:][:40]!r}")
        position = token.end()
        kind = token.lastgroup or ""
        value = token.group(kind) if kind else ""
        if kind == "comment" or (kind == "punct" and value == ","):
            continue
        if kind != "punct":
            if current is None:
                raise ValueError(f"{where}: a value outside a row")
            current.append(_seed_literal(kind, value))
        elif value == "(" and current is None:
            current = []
        elif value == ")" and current is not None:
            if len(current) != len(columns):
                raise ValueError(f"{where}: a seed row has {len(current)} values, not {len(columns)}")
            rows.append(dict(zip(columns, current, strict=True)))
            current = None
        elif value == ")":
            break
        else:
            raise ValueError(f"{where}: unexpected {value!r}")
    if current is not None:
        raise ValueError(f"{where}: the list ends inside a row")
    return rows, position


def read_seed_rows(migration: Path, table: str) -> list[dict[str, SeedValue]]:
    text = migration.read_text(encoding="utf-8")
    statement = re.compile(
        r"\bwith\s+seed\s*\((?P<columns>[^)]*)\)\s*as\s*\(\s*values\b(?P<body>.*?)\bon\s+conflict",
        re.IGNORECASE | re.DOTALL,
    )
    insert = re.compile(rf"\binsert\s+into\s+{re.escape(table)}\s*\((?P<columns>[^)]*)\)", re.IGNORECASE)
    found = [match for match in statement.finditer(text) if insert.search(match.group("body"))]
    if len(found) != 1:
        raise ValueError(f"{migration.name} holds {len(found)} seed statements for {table}; expected exactly 1")
    columns = [column.strip() for column in found[0].group("columns").split(",")]
    body = found[0].group("body")
    rows, position = _read_seed_list(f"{migration.name}: the seed of {table}", columns, body)
    target = insert.search(body, position)
    if target is None:
        raise ValueError(f"{migration.name}: the insert into {table} is not after the seed rows")
    inserted = [column.strip() for column in target.group("columns").split(",")]
    if inserted != columns:
        raise ValueError(f"{migration.name}: the insert into {table} names {inserted}, but the seed names {columns}")
    return rows


class InMemoryRawObjectStore:
    def __init__(self, bucket: str = "truealpha-raw") -> None:
        self.bucket = bucket
        self.objects: dict[str, bytes] = {}

    def store(self, capture: RawCapture) -> RawIngestionEnvelope:
        envelope = build_raw_envelope(capture, bucket=self.bucket)
        self.objects[envelope.object.key] = capture.body
        return envelope

    def get(self, ref: RawObjectRef) -> bytes:
        if ref.key not in self.objects:
            raise KeyError(f"object not found in memory store: {ref.key}")
        return self.objects[ref.key]


class IsolatedDatabase(str):
    name: str

    def __new__(cls, url: str, name: str) -> "IsolatedDatabase":
        instance = super().__new__(cls, url)
        instance.name = name
        return instance


def _admin_url_for(database_url: str, dbname: str = "postgres") -> str:
    base = urlsplit(database_url)
    return urlunsplit((base.scheme, base.netloc, f"/{dbname}", base.query, ""))


def _dbname_for(database_url: str) -> str:
    return urlsplit(database_url).path.lstrip("/") if "://" in database_url else database_url


def _close_with_connect(stack: ExitStack, connect_fn: Any) -> None:
    """Run stack teardown with the `psycopg.connect` active at entry, even when a test
    monkeypatches `psycopg.connect` inside the context and tears `monkeypatch` down later."""
    current = psycopg.connect
    psycopg.connect = connect_fn
    try:
        stack.close()
    finally:
        psycopg.connect = current


@contextmanager
def isolated_test_database(
    name_prefix: str = "test",
    *,
    template: str | None = "truealpha",
    database_url: str | None = None,
    connect_timeout: int = 3,
    apply_chain: bool = True,
    name: str | None = None,
) -> Iterator[IsolatedDatabase]:
    """Create a database, yield its URL, and drop it. `apply_chain=False` gives an empty database.
    `name` sets the exact database name."""
    import pytest
    from infra2_sdk.testkit import test_database

    base_url = guard_db_write(database_url)
    environ = {**os.environ, "DATABASE_URL": base_url, "TESTKIT_ALLOW_EXTERNAL_DB": "1"}
    effective_template = template if apply_chain else None
    migrate = apply_migration_chain if apply_chain else None
    prefix = f"truealpha_{name_prefix}"
    connect_at_enter = psycopg.connect

    def _enter(tpl: str | None) -> tuple[ExitStack, str]:
        stack = ExitStack()
        try:
            target_url = stack.enter_context(
                test_database(
                    base_url,
                    template=tpl,
                    migrate=migrate,
                    prefix=prefix,
                    name=name,
                    environ=environ,
                    connect_timeout=connect_timeout,
                )
            )
        except BaseException:
            stack.close()
            raise
        return stack, target_url

    try:
        try:
            stack, target_url = _enter(effective_template)
        except psycopg.errors.InvalidCatalogName:
            if effective_template is None:
                raise
            stack, target_url = _enter(None)
    except psycopg.OperationalError as error:
        if os.environ.get("DATABASE_URL") or os.environ.get(REQUIRE_RUNTIME_ENV):
            pytest.fail(f"configured Postgres is unreachable: {error}", pytrace=False)
        skip_or_fail(f"no local Postgres; CI runs the required integration coverage ({error})")
        return

    try:
        yield IsolatedDatabase(target_url, _dbname_for(target_url))
    finally:
        _close_with_connect(stack, connect_at_enter)


@contextmanager
def clone_test_database(
    source_database: str,
    name_prefix: str = "clone",
    *,
    connect_timeout: int = 3,
) -> Iterator[IsolatedDatabase]:
    from infra2_sdk.testkit import test_database

    base_url = guard_db_write(source_database if "://" in source_database else None)
    environ = {**os.environ, "DATABASE_URL": base_url, "TESTKIT_ALLOW_EXTERNAL_DB": "1"}
    connect_at_enter = psycopg.connect
    stack = ExitStack()
    try:
        target_url = stack.enter_context(
            test_database(
                base_url,
                template=source_database,
                prefix=f"truealpha_{name_prefix}",
                environ=environ,
                connect_timeout=connect_timeout,
            )
        )
    except BaseException:
        stack.close()
        raise
    try:
        yield IsolatedDatabase(target_url, _dbname_for(target_url))
    finally:
        _close_with_connect(stack, connect_at_enter)


SYNTHETIC_PROVISIONAL_DEFINITION_VERSION = "0.0.1-synthetic-provisional"


def synthetic_provisional_strategy_definition() -> LargeModelValueV0Definition:
    payload = copy.deepcopy(load_live_strategy_corpus()["strategy_definition"])
    payload["definition_version"] = SYNTHETIC_PROVISIONAL_DEFINITION_VERSION
    payload["provisional_semantics"] = True
    payload["tier_valuation"]["provisional_thresholds"] = True
    return LargeModelValueV0Definition.model_validate_json(json.dumps(payload))
