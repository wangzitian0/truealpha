"""llm-service refuses to boot on an environment its manifest says is incomplete (#759)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from llm_service import main
from llm_service.config import Settings
from pydantic import SecretStr

pytestmark = pytest.mark.gate

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_the_image_ships_the_manifest_where_the_service_reads_it() -> None:
    """The Dockerfile's runtime stage copies only what it names; the manifest must be one
    of those things, at the path `main` reads relative to the image's working directory."""
    dockerfile = (REPO_ROOT / "apps/llm-service/Dockerfile").read_text(encoding="utf-8").splitlines()
    assert f"COPY {main.ENV_MANIFEST_PATH} ./{main.ENV_MANIFEST_PATH}" in dockerfile
    assert (REPO_ROOT / main.ENV_MANIFEST_PATH).is_file()


def test_a_deployed_boot_refuses_a_missing_injected_value_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """Through the app's own lifespan, not the helper: the wiring is the deliverable. The
    refusal happens before the MCP session manager starts, so nothing is left half-open."""
    monkeypatch.delenv("GIT_COMMIT_SHA", raising=False)
    monkeypatch.setattr(main, "settings", Settings(_env_file=None, environment="staging"))
    with pytest.raises(ValueError, match="GIT_COMMIT_SHA") as failure:
        with TestClient(main.app):
            pass
    assert "postgresql://" not in str(failure.value), "names only, never values"


def test_a_deployed_boot_refuses_a_missing_mcp_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    """#42: the deployment must inject MCP_BEARER_TOKEN, SECRET_KEY, S3_*, and DATABASE_URL."""
    for name, value in {
        "GIT_COMMIT_SHA": "abc1234",
        "CONFIGURATION_SHA256": "c" * 64,
        "ENVIRONMENT": "staging",
        "DATABASE_URL": "postgresql://app_service_login:pw@db:5432/truealpha",
        "SECRET_KEY": "test-secret-key",
        "S3_ENDPOINT": "http://127.0.0.1:9000",
        "S3_ACCESS_KEY": "s3-access",
        "S3_SECRET_KEY": "s3-secret",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("MCP_BEARER_TOKEN", raising=False)
    monkeypatch.setattr(main, "settings", Settings(_env_file=None, environment="staging"))
    with pytest.raises(ValueError) as failure:
        main.refuse_to_boot_on_a_missing_environment()
    assert "MCP_BEARER_TOKEN" in str(failure.value)
    assert "GIT_COMMIT_SHA" not in str(failure.value)
    assert "CONFIGURATION_SHA256" not in str(failure.value)
    monkeypatch.setenv("MCP_BEARER_TOKEN", "test-mcp-token")
    assert main.refuse_to_boot_on_a_missing_environment() is None

    for required_var in ("DATABASE_URL", "S3_ACCESS_KEY", "S3_SECRET_KEY"):
        monkeypatch.setenv(required_var, "")
        with pytest.raises(ValueError, match=required_var):
            main.refuse_to_boot_on_a_missing_environment()
        monkeypatch.setenv(
            required_var, "postgresql://u:p@db:5432/truealpha" if required_var == "DATABASE_URL" else "val"
        )


def test_a_deployed_boot_refuses_a_missing_configuration_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deployment injects CONFIGURATION_SHA256 (infra2_sdk shared env); a deployed boot without it fails."""
    for name, value in {
        "GIT_COMMIT_SHA": "abc1234",
        "ENVIRONMENT": "staging",
        "DATABASE_URL": "postgresql://app_service_login:pw@db:5432/truealpha",
        "SECRET_KEY": "test-secret-key",
        "S3_ENDPOINT": "http://127.0.0.1:9000",
        "S3_ACCESS_KEY": "s3-access",
        "S3_SECRET_KEY": "s3-secret",
        "MCP_BEARER_TOKEN": "test-mcp-token",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("CONFIGURATION_SHA256", raising=False)
    monkeypatch.setattr(main, "settings", Settings(_env_file=None, environment="staging"))
    with pytest.raises(ValueError, match="CONFIGURATION_SHA256"):
        main.refuse_to_boot_on_a_missing_environment()


def test_a_local_boot_tolerates_what_nothing_injects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GIT_COMMIT_SHA", raising=False)
    monkeypatch.setattr(main, "settings", Settings(_env_file=None, environment="dev"))
    assert main.refuse_to_boot_on_a_missing_environment() is None


def test_an_empty_environment_value_does_not_shadow_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """The inherited `env_ignore_empty`: a blank DATABASE_URL is the default, not "" (#759)."""
    monkeypatch.setenv("DATABASE_URL", "")
    assert Settings(_env_file=None).database_url == Settings.model_fields["database_url"].default


def test_llm_service_settings_owns_migrations_auth_and_s3_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert {"secret_key", "access_token_expire_minutes", "s3_endpoint", "s3_documents_prefix"} <= set(
        Settings.model_fields
    )
    assert not any(name.startswith("llm_") for name in Settings.model_fields)
    monkeypatch.setenv("MIGRATIONS_DATABASE_URL", "postgresql://admin:secret@db:5432/truealpha")
    resolved = Settings(_env_file=None)
    assert isinstance(resolved.migrations_database_url, SecretStr)
    assert resolved.migrations_database_url.get_secret_value() == "postgresql://admin:secret@db:5432/truealpha"
