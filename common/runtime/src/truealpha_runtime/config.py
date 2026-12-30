from __future__ import annotations

import os
import re
from functools import cached_property
from typing import Any

from infra2_sdk.config import EnvironmentTier, RuntimeEnvKey
from infra2_sdk.config import resolve_tier as _resolve_tier
from infra2_sdk.storage import S3, Postgres
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_S3_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")

DEFAULT_DATABASE_URL = "postgresql://postgres:postgres@localhost:55432/truealpha"
DEPLOYED_TIERS = (
    EnvironmentTier.PREVIEW,
    EnvironmentTier.STAGING,
    EnvironmentTier.PRODUCTION,
)
_DEPLOYED_TIERS = frozenset(DEPLOYED_TIERS)


def is_deployed_tier(tier: EnvironmentTier) -> bool:
    return tier in _DEPLOYED_TIERS


def _schema_field(default: Any, group: str, **kw: Any) -> Any:
    meta_keys = ("empty_ok", "sensitive", "required", "required_in")
    extra: dict[str, Any] = {"group": group, **{k: kw.pop(k) for k in meta_keys if k in kw}}
    return Field(default=default, json_schema_extra=extra, **kw)


def database_url_field() -> Any:
    return _schema_field(
        DEFAULT_DATABASE_URL,
        "postgres",
        sensitive=True,
        empty_ok=True,
        required_in=DEPLOYED_TIERS,
        validation_alias=RuntimeEnvKey.DATABASE_URL.value,
    )


_PREVIEW_SLOT_RE = re.compile(
    r"\A(?:canary|branch-[a-z0-9][a-z0-9._-]*|commit-[0-9a-f]{7,40}|tag-v[0-9]+-[0-9]+-[0-9]+)\Z"
)


def _is_preview_slot(environment: str) -> bool:
    """Match infra2 preview slot names until infra2 sends ENVIRONMENT=preview (#514)."""
    cleaned = environment.strip().lower().removeprefix("preview/")
    return bool(_PREVIEW_SLOT_RE.match(cleaned))


def resolve_environment_tier(environment: str, *, github_actions: bool = False) -> EnvironmentTier:
    if isinstance(environment, str) and _is_preview_slot(environment):
        return EnvironmentTier.PREVIEW
    try:
        return _resolve_tier(environment, github_actions=github_actions)
    except ValueError:
        raise ValueError(f"unknown ENVIRONMENT: {environment!r}") from None


class CoreRuntimeSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        case_sensitive=False,
        env_ignore_empty=True,
        populate_by_name=True,
    )

    environment: str = _schema_field(
        "dev", "runtime", required_in=DEPLOYED_TIERS, validation_alias=RuntimeEnvKey.ENVIRONMENT.value
    )
    git_commit_sha: str = _schema_field(
        "unknown", "runtime", required_in=DEPLOYED_TIERS, validation_alias=RuntimeEnvKey.GIT_COMMIT_SHA.value
    )
    database_url: str = database_url_field()
    database_connect_timeout_seconds: int = _schema_field(5, "postgres", ge=1, le=60)

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: str) -> str:
        try:
            Postgres(url=value)
        except ValueError as exc:
            raise ValueError("DATABASE_URL must use PostgreSQL") from exc
        return value

    @cached_property
    def environment_tier(self) -> EnvironmentTier:
        return resolve_environment_tier(self.environment, github_actions=os.getenv("GITHUB_ACTIONS") == "true")

    @property
    def is_deployed(self) -> bool:
        return is_deployed_tier(self.environment_tier)

    def to_postgres(
        self,
        *,
        connect_timeout: float | None = None,
        statement_timeout: float | None = None,
        pool_timeout: float | None = None,
    ) -> Postgres:
        default_timeout = float(self.database_connect_timeout_seconds)
        return Postgres(
            url=self.database_url,
            connect_timeout=default_timeout if connect_timeout is None else float(connect_timeout),
            statement_timeout=statement_timeout,
            pool_timeout=pool_timeout,
        )


class ObjectStorageSettings(CoreRuntimeSettings):
    """Runtime settings with S3 object-storage access (without data-engine raw prefix)."""

    s3_endpoint: str | None = _schema_field(
        None, "s3", required_in=DEPLOYED_TIERS, validation_alias=RuntimeEnvKey.S3_ENDPOINT.value
    )
    s3_access_key: str = _schema_field(
        "",
        "s3",
        empty_ok=True,
        sensitive=True,
        required_in=DEPLOYED_TIERS,
        validation_alias=RuntimeEnvKey.S3_ACCESS_KEY.value,
    )
    s3_secret_key: SecretStr = _schema_field(
        SecretStr(""),
        "s3",
        empty_ok=True,
        required_in=DEPLOYED_TIERS,
        validation_alias=RuntimeEnvKey.S3_SECRET_KEY.value,
    )
    s3_bucket: str = _schema_field("truealpha-raw", "s3", validation_alias=RuntimeEnvKey.S3_BUCKET.value)
    s3_region: str = _schema_field("us-east-1", "s3", validation_alias=RuntimeEnvKey.S3_REGION.value)
    s3_use_path_style: bool = _schema_field(True, "s3", validation_alias=RuntimeEnvKey.S3_USE_PATH_STYLE.value)
    s3_connect_timeout_seconds: int = _schema_field(5, "s3", ge=1, le=60)
    # Backend OTel keys declared explicitly; browser NEXT_PUBLIC_* keys live in SDK browser_telemetry (v4.19.4, #514).
    otel_exporter_otlp_endpoint: str = _schema_field(
        "", "telemetry", empty_ok=True, validation_alias=RuntimeEnvKey.OTEL_EXPORTER_OTLP_ENDPOINT.value
    )
    otel_resource_attributes: str = _schema_field(
        "", "telemetry", empty_ok=True, validation_alias=RuntimeEnvKey.OTEL_RESOURCE_ATTRIBUTES.value
    )
    otel_sdk_disabled: str = _schema_field(
        "", "telemetry", empty_ok=True, validation_alias=RuntimeEnvKey.OTEL_SDK_DISABLED.value
    )
    otel_traces_sampler: str = _schema_field(
        "", "telemetry", empty_ok=True, validation_alias=RuntimeEnvKey.OTEL_TRACES_SAMPLER.value
    )
    otel_traces_sampler_arg: str = _schema_field(
        "", "telemetry", empty_ok=True, validation_alias=RuntimeEnvKey.OTEL_TRACES_SAMPLER_ARG.value
    )
    otel_metric_export_interval: str = _schema_field(
        "", "telemetry", empty_ok=True, validation_alias=RuntimeEnvKey.OTEL_METRIC_EXPORT_INTERVAL.value
    )

    @field_validator("s3_bucket")
    @classmethod
    def validate_bucket(cls, value: str) -> str:
        cleaned = value.strip()
        if not _S3_BUCKET_RE.fullmatch(cleaned) or ".." in cleaned:
            raise ValueError("S3_BUCKET must be a lowercase S3-compatible bucket name")
        return cleaned

    @property
    def may_create_bucket(self) -> bool:
        return self.environment_tier in {
            EnvironmentTier.LOCAL_DEV,
            EnvironmentTier.LOCAL_TEST,
            EnvironmentTier.GITHUB_CI,
        }

    def to_s3_settings(self, *, connect_timeout: float | None = None, read_timeout: float | None = None) -> S3:
        endpoint = (self.s3_endpoint or "").strip()
        access_key = self.s3_access_key.strip()
        secret_key = self.s3_secret_key.get_secret_value().strip()
        if not endpoint:
            raise ValueError("S3_ENDPOINT must not be empty")
        if not access_key or not secret_key:
            raise ValueError("S3_ACCESS_KEY and S3_SECRET_KEY must not be empty")
        default_timeout = float(self.s3_connect_timeout_seconds)
        return S3(
            endpoint_url=endpoint,
            bucket=self.s3_bucket,
            access_key_id=access_key,
            secret_access_key=secret_key,
            region=self.s3_region,
            use_path_style=self.s3_use_path_style,
            connect_timeout=default_timeout if connect_timeout is None else float(connect_timeout),
            read_timeout=default_timeout if read_timeout is None else float(read_timeout),
        )


class RuntimeSettings(ObjectStorageSettings):
    """Data-engine runtime settings including raw-capture object prefix."""

    s3_raw_prefix: str = _schema_field("raw", "s3")

    @property
    def writes_gzip_raw_objects(self) -> bool:
        """Production writes plain raw objects until its bucket is converted (#1966, slice 4)."""
        return self.environment_tier is not EnvironmentTier.PRODUCTION
