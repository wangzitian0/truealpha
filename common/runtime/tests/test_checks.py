from __future__ import annotations

from unittest.mock import MagicMock

import psycopg
import pytest
from botocore.exceptions import ClientError
from infra2_sdk.service import ProbeResult
from truealpha_runtime import checks as checks_module
from truealpha_runtime.checks import (
    GraphStoreCheck,
    ObjectStorageCheck,
    redact_postgres_exception,
    redact_s3_exception,
)
from truealpha_runtime.cli import main as cli_main
from truealpha_runtime.config import RuntimeSettings

pytestmark = pytest.mark.smoke


class FakeConnection:
    def __init__(self, query_result: tuple | None = None) -> None:
        self.query_result = query_result
        self.executed_queries: list[str] = []

    def __enter__(self) -> FakeConnection:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        pass

    def execute(self, query: str) -> FakeConnection:
        self.executed_queries.append(query)
        return self

    def cursor(self) -> FakeConnection:
        return self

    def fetchone(self) -> tuple | None:
        return self.query_result


class FakeS3Client:
    def __init__(self, *, bucket_exists: bool = True) -> None:
        self.bucket_exists = bucket_exists

    def head_bucket(self, *, Bucket: str) -> dict:
        if not self.bucket_exists:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadBucket")
        return {}


def test_database_check_reports_present_when_select_1_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_conn = FakeConnection(query_result=(1,))
    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: fake_conn)

    settings = RuntimeSettings(
        database_url="postgresql://user:pass@localhost:5432/testdb",
        _env_file=None,
    )
    result = settings.to_postgres(
        connect_timeout=min(float(settings.database_connect_timeout_seconds), 2.0),
        statement_timeout=1.5,
        pool_timeout=1.5,
    ).probe(name="database", pooled=True)

    assert isinstance(result, ProbeResult)
    assert result.ok is True
    assert result.name == "database"
    assert result.detail == "ok"
    assert result.duration_ms >= 0


def test_database_check_redacts_credentials_on_connection_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_password = "supersecretpassword123"

    def raise_connect(*args, **kwargs):
        raise psycopg.OperationalError(f"connection to server at 'localhost', password '{secret_password}' failed")

    monkeypatch.setattr(psycopg, "connect", raise_connect)

    settings = RuntimeSettings(
        database_url=f"postgresql://user:{secret_password}@localhost:5432/testdb",
        _env_file=None,
    )
    result = settings.to_postgres(
        connect_timeout=min(float(settings.database_connect_timeout_seconds), 2.0),
        statement_timeout=1.5,
        pool_timeout=1.5,
    ).probe(name="database", pooled=True)

    assert result.ok is False
    assert result.name == "database"
    assert secret_password not in result.detail
    assert "[REDACTED]" in result.detail


LEAKED_PASSWORD = "supersecretpassword123"
LEAKED_DSN = f"postgresql://user:{LEAKED_PASSWORD}@localhost:5432/testdb"


class LeakyError(Exception):
    """An error whose message carries the DSN and the bare password."""

    def __init__(self) -> None:
        super().__init__(f"cannot use {LEAKED_DSN}; password {LEAKED_PASSWORD} rejected")


def _leaky_settings() -> RuntimeSettings:
    return RuntimeSettings(database_url=LEAKED_DSN, _env_file=None)


def _raise_leaky(*args, **kwargs):
    raise LeakyError


def test_database_check_redacts_dsn_and_password_on_leaky_connection_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(psycopg, "connect", _raise_leaky)

    leaky = _leaky_settings()
    result = leaky.to_postgres(
        connect_timeout=min(float(leaky.database_connect_timeout_seconds), 2.0),
        statement_timeout=1.5,
        pool_timeout=1.5,
    ).probe(name="database", pooled=True)

    assert result.ok is False
    assert result.detail.startswith("LeakyError: ")
    assert LEAKED_PASSWORD not in result.detail
    assert LEAKED_DSN not in result.detail
    assert "[REDACTED]" in result.detail


def test_graph_store_check_redacts_dsn_and_password_on_connection_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(psycopg, "connect", _raise_leaky)

    result = GraphStoreCheck(_leaky_settings()).probe()

    assert result.ok is False
    assert result.detail.startswith("LeakyError: ")
    assert LEAKED_PASSWORD not in result.detail
    assert LEAKED_DSN not in result.detail
    assert "[REDACTED]" in result.detail


def test_graph_store_check_reports_only_the_error_type_when_settings_construction_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(psycopg, "connect", _raise_leaky)
    monkeypatch.setattr(checks_module, "Postgres", _raise_leaky)

    result = GraphStoreCheck(_leaky_settings()).probe()

    assert result.ok is False
    assert result.detail == "LeakyError"


def test_graph_store_check_reports_present_when_tables_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_conn = FakeConnection(query_result=("staging.entities", "staging.entity_aliases", "staging.entity_relations"))
    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: fake_conn)

    settings = RuntimeSettings(
        database_url="postgresql://user:pass@localhost:5432/testdb",
        _env_file=None,
    )
    result = GraphStoreCheck(settings).probe()

    assert result.ok is True
    assert result.name == "graph_store"
    assert "present" in result.detail


def test_graph_store_check_reports_absent_when_tables_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_conn = FakeConnection(query_result=(None, "staging.entity_aliases", "staging.entity_relations"))
    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: fake_conn)

    settings = RuntimeSettings(
        database_url="postgresql://user:pass@localhost:5432/testdb",
        _env_file=None,
    )
    result = GraphStoreCheck(settings).probe()

    assert result.ok is False
    assert result.name == "graph_store"
    assert "missing" in result.detail


def test_object_storage_check_reports_present_when_bucket_accessible() -> None:
    fake_client = FakeS3Client(bucket_exists=True)
    store = MagicMock()
    store.client = fake_client
    store.s3_settings = MagicMock()
    store.s3_settings.bucket = "test-bucket"
    store.s3_settings.access_key_id = "test-key"
    store.s3_settings.secret_access_key = "test-secret"

    settings = RuntimeSettings(_env_file=None)
    result = ObjectStorageCheck(settings, store=store).probe()

    assert result.ok is True
    assert result.name == "object_storage"


def test_object_storage_check_reports_absent_on_error() -> None:
    fake_client = FakeS3Client(bucket_exists=False)
    store = MagicMock()
    store.client = fake_client
    store.s3_settings = MagicMock()
    store.s3_settings.bucket = "test-bucket"
    store.s3_settings.access_key_id = "test-key"
    store.s3_settings.secret_access_key = "test-secret"

    settings = RuntimeSettings(_env_file=None)
    result = ObjectStorageCheck(settings, store=store).probe()

    assert result.ok is False
    assert result.name == "object_storage"


def test_object_storage_check_caches_store_across_probes_until_config_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[object] = []

    class _FakeS3:
        def __init__(self, settings: RuntimeSettings) -> None:
            self.settings = settings
            created.append(self)

        def probe(self, *, name: str = "s3") -> ProbeResult:
            return ProbeResult(name=name, ok=True, detail="ok", duration_ms=0.1)

        def close(self) -> None:
            return None

    monkeypatch.setattr(RuntimeSettings, "to_s3_settings", lambda self, **_kw: _FakeS3(self))
    settings = RuntimeSettings(s3_endpoint="http://s3.local", s3_access_key="k", s3_secret_key="s", _env_file=None)
    check = ObjectStorageCheck(settings)

    assert check.probe().ok is True
    assert check.probe().ok is True
    assert len(created) == 1

    settings.s3_endpoint = "http://s3-other.local"
    assert check.probe().ok is True
    assert len(created) == 2

    settings.s3_region = "eu-west-1"
    assert check.probe().ok is True
    assert len(created) == 3

    settings.s3_connect_timeout_seconds = 10
    assert check.probe().ok is True
    assert len(created) == 4


def test_object_storage_check_hashes_secrets_in_store_key_and_closes_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed: list[object] = []

    class _FakeS3:
        def probe(self, *, name: str = "s3") -> ProbeResult:
            return ProbeResult(name=name, ok=True, detail="ok", duration_ms=0.1)

        def close(self) -> None:
            closed.append(self)

    monkeypatch.setattr(RuntimeSettings, "to_s3_settings", lambda self, **_kw: _FakeS3())
    settings = RuntimeSettings(
        s3_endpoint="http://s3.local",
        s3_access_key="k",
        s3_secret_key="super-secret-s3-key",
        _env_file=None,
    )
    check = ObjectStorageCheck(settings)
    assert check.probe().ok is True
    assert check._store_key is not None
    assert "super-secret-s3-key" not in str(check._store_key)
    assert "http://s3.local" not in str(check._store_key)
    check.close()
    assert len(closed) == 1


def test_redact_s3_exception_handles_secret_types_and_missing_fields() -> None:
    from types import SimpleNamespace

    from pydantic import SecretStr

    exc = RuntimeError("auth failed key=access-99 secret=secret-77")
    scrubbed_secret_str = redact_s3_exception(
        exc,
        SimpleNamespace(s3_access_key="access-99", s3_secret_key=SecretStr("secret-77")),
    )
    assert "access-99" not in scrubbed_secret_str
    assert "secret-77" not in scrubbed_secret_str

    scrubbed_plain = redact_s3_exception(
        exc,
        SimpleNamespace(s3_access_key=None, s3_secret_key="secret-77"),
    )
    assert "secret-77" not in scrubbed_plain

    scrubbed_empty = redact_s3_exception(RuntimeError("generic boom"), SimpleNamespace())
    assert "RuntimeError:" in scrubbed_empty


def test_cli_check_live_runs_check_health_and_exits_nonzero_when_required_probe_absent(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_conn = FakeConnection(query_result=(1,))
    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: fake_conn)
    # Port 9 (discard) has no S3 listener, so the absent probe does not depend on the host's S3 or test order.
    monkeypatch.setenv("S3_ENDPOINT", "http://127.0.0.1:9")
    monkeypatch.setenv("S3_CONNECT_TIMEOUT_SECONDS", "1")

    exit_code = cli_main(["check", "--live"])
    out = capsys.readouterr().out

    assert exit_code == 1
    assert "database: present" in out
    assert "graph_store: present" in out
    assert "object_storage: absent" in out
    assert not hasattr(checks_module, "run_dependency_checks")


def test_redact_postgres_exception_scrubs_dsn_password() -> None:
    url = "postgresql://app_service_login:SuperSecret99@db.internal:5432/truealpha"
    redacted = redact_postgres_exception(RuntimeError(f"failed connecting to {url}"), database_url=url)
    assert "SuperSecret99" not in redacted
    assert "RuntimeError:" in redacted


class _RecordingStore:
    calls: list[str] = []
    fail = False

    def __init__(self, settings: RuntimeSettings) -> None:
        self.settings = settings

    def ensure_bucket(self) -> None:
        type(self).calls.append(self.settings.s3_bucket)
        if type(self).fail:
            from truealpha_runtime.storage import StorageError

            raise StorageError("cannot access or create bucket truealpha-raw: refused")


def test_cli_ensure_bucket_calls_the_store_once_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import truealpha_runtime.cli as cli_module

    monkeypatch.setattr(_RecordingStore, "calls", [])
    monkeypatch.setattr(_RecordingStore, "fail", False)
    monkeypatch.setattr(cli_module, "S3RawObjectStore", _RecordingStore)

    assert cli_main(["ensure-bucket"]) == 0
    assert _RecordingStore.calls == ["truealpha-raw"]
    assert "bucket truealpha-raw ready" in capsys.readouterr().out


def test_cli_ensure_bucket_exits_one_when_the_store_refuses(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import truealpha_runtime.cli as cli_module

    monkeypatch.setattr(_RecordingStore, "calls", [])
    monkeypatch.setattr(_RecordingStore, "fail", True)
    monkeypatch.setattr(cli_module, "S3RawObjectStore", _RecordingStore)

    assert cli_main(["ensure-bucket"]) == 1
    assert _RecordingStore.calls == ["truealpha-raw"]
    assert "cannot access or create bucket" in capsys.readouterr().out


def test_redact_postgres_exception_scrubs_url_and_normalized_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    from truealpha_runtime import checks as checks_mod

    class _FakePostgres:
        url = "postgresql://svc:raw-url-secret@db:5432/app"
        dsn = "postgresql://svc:norm-dsn-secret@db:5432/app?connect_timeout=5"

        def __init__(self, *, url: str, connect_timeout: float) -> None:
            del url, connect_timeout

    monkeypatch.setattr(checks_mod, "Postgres", _FakePostgres)
    exc = RuntimeError(
        "connect failed for postgresql://svc:raw-url-secret@db:5432/app (pw1=raw-url-secret, norm_tok norm-dsn-secret)"
    )
    scrubbed = checks_mod.redact_postgres_exception(exc, database_url="postgresql://svc:raw-url-secret@db:5432/app")
    assert "raw-url-secret" not in scrubbed
    assert "norm-dsn-secret" not in scrubbed
    assert "://db:5432/app" in scrubbed
    assert "[REDACTED]" in scrubbed
