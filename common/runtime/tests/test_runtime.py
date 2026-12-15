from datetime import UTC, datetime

import pytest
from botocore.exceptions import ClientError
from infra2_sdk.storage import S3
from truealpha_contracts.models import DataSource, RawCapture
from truealpha_runtime import (
    EnvironmentTier,
    RuntimeSettings,
    S3RawObjectStore,
    resolve_environment_tier,
)

pytestmark = pytest.mark.deps


class FakeS3:
    def __init__(self):
        self.bucket_exists = False
        self.objects = {}
        self.put_count = 0

    def head_bucket(self, *, Bucket):
        if not self.bucket_exists:
            raise ClientError({"Error": {"Code": "404"}}, "HeadBucket")

    def create_bucket(self, **kwargs):
        self.bucket_exists = True

    def head_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"ContentLength": len(self.objects[Key])}

    def put_object(self, *, Bucket, Key, Body, **kwargs):
        self.put_count += 1
        self.objects[Key] = Body


def test_environment_resolution_is_explicit():
    assert resolve_environment_tier("dev") is EnvironmentTier.LOCAL_DEV
    assert resolve_environment_tier("ci", github_actions=True) is EnvironmentTier.GITHUB_CI


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("local_dev", "local_dev"),
        ("local_test", "local_test"),
        ("github_ci", "github_ci"),
        ("pr-42", "preview"),
        ("staging", "staging"),
        ("prod", "production"),
    ],
)
def test_runtime_accepts_the_shared_sdk_environment_vocabulary(value, expected):
    from infra2_sdk.config import EnvironmentTier as SDKEnvironmentTier

    assert resolve_environment_tier(value) is SDKEnvironmentTier(expected)


def test_unknown_environment_keeps_the_app_error_contract():
    with pytest.raises(ValueError, match="unknown ENVIRONMENT"):
        resolve_environment_tier("unknown-tier")


def test_retired_app_env_alias_is_not_accepted_as_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    from truealpha_runtime import CoreRuntimeSettings

    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.setenv("APP_ENV", "staging")
    assert CoreRuntimeSettings(_env_file=None).environment == "dev"
    monkeypatch.setenv("ENVIRONMENT", "staging")
    assert CoreRuntimeSettings(_env_file=None).environment == "staging"


def test_an_empty_environment_value_does_not_shadow_the_default(monkeypatch):
    """`DATABASE_URL=""` -- an unrendered template line -- falls through to the default.
    Before `env_ignore_empty` it reached the URL validator as "" and
    refused the whole service as not-PostgreSQL (#759)."""
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("S3_BUCKET", "")
    settings = RuntimeSettings(_env_file=None, environment="test")
    assert settings.database_url == RuntimeSettings.model_fields["database_url"].default
    assert settings.s3_bucket == "truealpha-raw"


def test_runtime_settings_converts_to_s3_settings():
    from truealpha_runtime import CoreRuntimeSettings

    assert issubclass(RuntimeSettings, CoreRuntimeSettings)
    assert set(CoreRuntimeSettings.model_fields) == {
        "environment",
        "git_commit_sha",
        "database_url",
        "database_connect_timeout_seconds",
    }
    assert "s3_documents_prefix" not in RuntimeSettings.model_fields
    settings = RuntimeSettings(
        _env_file=None,
        environment="test",
        database_url="postgresql://user:pass@127.0.0.1:5432/testdb",
        s3_bucket="my-bucket",
        s3_endpoint="http://localhost:9000",
        s3_access_key="s3local",
        s3_secret_key="s3_local_secret",
    )
    s3 = settings.to_s3_settings()
    assert s3.bucket == "my-bucket"
    assert settings.s3_raw_prefix == "raw"
    assert s3.use_path_style is True
    assert isinstance(s3, S3)

    with pytest.raises(ValueError, match="S3_ENDPOINT"):
        RuntimeSettings(_env_file=None, environment="test", s3_endpoint=None).to_s3_settings()


def test_s3_raw_object_store_and_check_refuse_blank_endpoint():
    from truealpha_contracts.models import RawObjectRef
    from truealpha_runtime.checks import ObjectStorageCheck

    settings = RuntimeSettings(_env_file=None, environment="test", s3_endpoint="   ")
    store = S3RawObjectStore(settings)
    capture = RawCapture(
        source=DataSource.SEC,
        source_record_id="0001564590-20-006422",
        body=b"{}",
        content_type="application/json",
        fetched_at=datetime(2026, 7, 10, tzinfo=UTC),
    )
    ref = RawObjectRef(
        bucket="truealpha-raw",
        key="raw/sec/2026/07/10/test",
        sha256="a" * 64,
        byte_length=2,
        content_type="application/json",
    )
    with pytest.raises(RuntimeError, match="S3_ENDPOINT is not configured"):
        store.ensure_bucket()
    with pytest.raises(RuntimeError, match="S3_ENDPOINT is not configured"):
        store.store(capture)
    with pytest.raises(RuntimeError, match="S3_ENDPOINT is not configured"):
        store.get(ref)
    result = ObjectStorageCheck(settings, store=store).probe()
    assert result.ok is False
    assert "S3_ENDPOINT is not configured" in (result.detail or "")


def test_s3_client_construction_uses_infra2_sdk_and_forces_path_style_addressing():
    """S3RawObjectStore builds its client through infra2_sdk.storage from
    resolved RuntimeSettings values with use_path_style=True for the local S3 engine."""
    settings = RuntimeSettings(
        _env_file=None,
        environment="test",
        s3_endpoint="http://localhost:9000",
        s3_access_key="s3local",
        s3_secret_key="s3_local_secret",
    )

    store = S3RawObjectStore(settings)

    assert store.client.meta.config.s3["addressing_style"] == "path"
    assert store.client.meta.endpoint_url == settings.s3_endpoint
    assert store.client.meta.region_name == settings.s3_region
    assert store.s3_settings.use_path_style is True


def test_run_python_probe_scrubs_runtime_env_contract_keys(monkeypatch):
    from importlib.resources import files

    import yaml
    from truealpha_runtime.testing import run_python_probe

    contract = yaml.safe_load(files("infra2_sdk").joinpath("data/shared_env.yaml").read_text(encoding="utf-8")) or {}
    contract_keys = sorted({item["name"] for group in contract["groups"].values() for item in group})
    for key in contract_keys:
        monkeypatch.setenv(key, f"ambient-{key}")
    monkeypatch.setenv("OTEL_CUSTOM_AMBIENT", "ambient-otel")
    monkeypatch.setenv("UNRELATED_AMBIENT_VAR", "kept")

    proc = run_python_probe(
        "import json, os; print(json.dumps({k: os.environ.get(k) for k in "
        f"{contract_keys + ['OTEL_CUSTOM_AMBIENT', 'UNRELATED_AMBIENT_VAR']!r}"
        "}))",
        {},
    )
    assert proc.returncode == 0, proc.stderr
    import json

    observed = json.loads(proc.stdout)
    for key in contract_keys:
        assert observed[key] is None, f"{key} leaked from ambient environment into probe"
    assert observed["OTEL_CUSTOM_AMBIENT"] is None
    assert observed["UNRELATED_AMBIENT_VAR"] == "kept"


def test_raw_storage_is_content_addressed_and_idempotent():
    client = FakeS3()
    settings = RuntimeSettings(_env_file=None, environment="test")
    store = S3RawObjectStore(settings, client=client)
    capture = RawCapture(
        source=DataSource.SEC,
        source_record_id="0001564590-20-006422",
        body=b'{"entityName":"Datadog, Inc."}',
        content_type="application/json",
        fetched_at=datetime(2026, 7, 10, tzinfo=UTC),
    )

    first = store.store(capture)
    second = store.store(capture)

    assert first.object.key == second.object.key
    assert first.object.uri.startswith("s3://truealpha-raw/raw/sec/")
    assert client.put_count == 1


def test_importing_runtime_and_llm_service_does_not_instantiate_runtime_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1375 (G1), #1389 (F1): neither `truealpha_runtime` nor `llm_service.main` instantiates settings on import."""
    import truealpha_runtime
    import truealpha_runtime.config as runtime_config
    from llm_service.config import Settings as LlmSettings
    from truealpha_runtime import CoreRuntimeSettings
    from truealpha_runtime.testing import run_python_probe

    assert "runtime_settings" not in dir(truealpha_runtime)
    assert "runtime_settings" not in dir(runtime_config)

    proc = run_python_probe("import truealpha_runtime, llm_service.main", {"S3_BUCKET": "INVALID_UPPERCASE"})
    assert proc.returncode == 0, proc.stderr

    monkeypatch.setenv("S3_BUCKET", "INVALID_UPPERCASE")
    core = CoreRuntimeSettings(_env_file=None, environment="test")
    assert core.environment == "test"

    with pytest.raises(ValueError, match="S3_BUCKET must be a lowercase"):
        LlmSettings(_env_file=None, environment="test")
    with pytest.raises(ValueError, match="S3_BUCKET must be a lowercase"):
        RuntimeSettings(_env_file=None, environment="test")


def test_database_url_field_shares_default_and_metadata_across_services() -> None:
    """#1375 (G4): CoreRuntimeSettings, data-engine, and llm-service share database_url_field."""
    from data_engine.config import Settings as DataEngineSettings
    from llm_service.config import Settings as LlmSettings
    from truealpha_runtime import CoreRuntimeSettings
    from truealpha_runtime.config import DEFAULT_DATABASE_URL

    for cls in (CoreRuntimeSettings, DataEngineSettings, LlmSettings):
        field = cls.model_fields["database_url"]
        assert field.default == DEFAULT_DATABASE_URL
        extra = field.json_schema_extra
        assert isinstance(extra, dict)
        assert extra["group"] == "postgres"
        assert extra["sensitive"] is True
        assert extra["empty_ok"] is True


def test_graph_store_check_switches_role_and_rejects_unknown_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    import psycopg
    from truealpha_runtime.checks import GraphStoreCheck

    settings = RuntimeSettings(_env_file=None, environment="test")
    with pytest.raises(ValueError, match="unsupported graph store database role"):
        GraphStoreCheck(settings, role="postgres")

    executed: list[str] = []

    class _Result:
        def fetchone(self) -> tuple[str, str, str]:
            return ("staging.entities", "staging.entity_aliases", "staging.entity_relations")

    class _Conn:
        def __enter__(self) -> object:
            return self

        def __exit__(self, *_a: object) -> bool:
            return False

        def execute(self, sql: str) -> _Result:
            executed.append(sql)
            return _Result()

    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _Conn())
    probe = GraphStoreCheck(settings, role="app_ops_reader").probe()
    assert probe.ok is True
    assert "set local role app_ops_reader" in executed
    assert "set local statement_timeout = '1500ms'" in executed
    assert any("to_regclass('staging.entities')" in sql for sql in executed)


def test_schema_drift_with_database_preserves_plus_and_unix_socket() -> None:
    from truealpha_tools.schema_drift import _with_database

    plus_dsn = _with_database(
        "postgresql://user:p%2Bas@db.local:5432/app?options=-c%20a%3Db%2Bc&dbname=app", "postgres"
    )
    assert plus_dsn == "postgresql://user:p%2Bas@db.local:5432/postgres?options=-c%20a%3Db%2Bc"

    unix_dsn = _with_database("postgresql:///truealpha?host=/tmp/pgsock", "postgres")
    assert unix_dsn == "postgresql:///postgres?host=/tmp/pgsock"


def test_pooled_connection_routes_explicit_psycopg_connect_through_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    import psycopg
    from infra2_sdk.storage import Postgres
    from truealpha_runtime.db_pool import pooled_connection

    seen: list[tuple[str, dict[str, object]]] = []

    class _FakeConn:
        def __enter__(self) -> object:
            return self

        def __exit__(self, *_a: object) -> bool:
            return False

    def _fake_connect(self: Postgres, **kwargs: object) -> _FakeConn:
        seen.append((self.dsn, kwargs))
        return _FakeConn()

    monkeypatch.setattr(Postgres, "connect", _fake_connect)
    with pooled_connection(
        "postgresql://user:pass@localhost:5432/testdb",
        connect_timeout=3,
        connect_fn=psycopg.connect,
        force_direct=True,
    ):
        pass
    assert len(seen) == 1
    assert seen[0][0] == "postgresql://user:pass@localhost:5432/testdb"
