from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from infra2_sdk.service import ProbeResult
from infra2_sdk.storage import S3, Postgres
from infra2_sdk.telemetry import redact

from truealpha_runtime.config import CoreRuntimeSettings, ObjectStorageSettings
from truealpha_runtime.storage import CachedS3

if TYPE_CHECKING:
    from truealpha_runtime.storage import S3RawObjectStore


def redact_postgres_exception(exc: Exception, *, database_url: str, connect_timeout_seconds: int = 5) -> str:
    """Scrub credentials from a PostgreSQL exception using SDK telemetry redaction."""
    try:
        postgres = Postgres(url=database_url, connect_timeout=float(connect_timeout_seconds))
    except Exception:  # noqa: BLE001
        return type(exc).__name__
    return redact(exc, extra_secrets=(postgres.url, postgres.dsn))


def _run_probe(name: str, fn: Callable[[], ProbeResult], on_error: Callable[[Exception], str]) -> ProbeResult:
    started = time.perf_counter()
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        return ProbeResult(
            name=name,
            ok=False,
            detail=on_error(exc),
            duration_ms=(time.perf_counter() - started) * 1000,
        )


_ALLOWED_GRAPH_ROLES: frozenset[str] = frozenset({"app_ops_reader"})


class GraphStoreCheck:
    name = "graph_store"

    def __init__(self, settings: CoreRuntimeSettings, *, role: str | None = None) -> None:
        if role is not None and role not in _ALLOWED_GRAPH_ROLES:
            raise ValueError(f"unsupported graph store database role: {role}")
        self.settings = settings
        self._role = role

    def probe(self) -> ProbeResult:
        started = time.perf_counter()

        def _check() -> ProbeResult:
            with self.settings.to_postgres(
                connect_timeout=min(float(self.settings.database_connect_timeout_seconds), 2.0),
                pool_timeout=1.5,
            ).connection(timeout=1.5) as connection:
                if self._role is not None:
                    connection.execute(f"set local role {self._role}")  # noqa: S608 — role checked against closed literal set
                connection.execute("set local statement_timeout = '1500ms'")
                row = connection.execute(
                    "select to_regclass('staging.entities'), to_regclass('staging.entity_aliases'), "
                    "to_regclass('staging.entity_relations')"
                ).fetchone()
            elapsed = (time.perf_counter() - started) * 1000
            if row is None or any(table is None for table in row):
                return ProbeResult(
                    name=self.name,
                    ok=False,
                    detail="Postgres entity graph tables are missing",
                    duration_ms=elapsed,
                )
            return ProbeResult(
                name=self.name,
                ok=True,
                detail="Postgres entity graph tables present",
                duration_ms=elapsed,
            )

        return _run_probe(
            self.name,
            _check,
            lambda exc: redact_postgres_exception(
                exc,
                database_url=self.settings.database_url,
                connect_timeout_seconds=self.settings.database_connect_timeout_seconds,
            ),
        )

    def __call__(self) -> ProbeResult:
        return self.probe()


def redact_s3_exception(exc: Exception, settings: Any) -> str:
    """Scrub S3 credentials from an exception using SDK telemetry redaction."""
    raw_access = getattr(settings, "s3_access_key", None)
    access_secret = raw_access.strip() if isinstance(raw_access, str) else ""
    raw_secret = getattr(settings, "s3_secret_key", None)
    get_secret = getattr(raw_secret, "get_secret_value", None)
    if callable(get_secret):
        secret_val = str(get_secret()).strip()
    elif isinstance(raw_secret, str):
        secret_val = raw_secret.strip()
    else:
        secret_val = ""
    secrets = tuple(v for v in (access_secret, secret_val) if v)
    return redact(exc, extra_secrets=secrets)


class ObjectStorageCheck:
    name = "object_storage"

    def __init__(self, settings: ObjectStorageSettings, *, store: S3RawObjectStore | None = None) -> None:
        self.settings = settings
        self._injected_store = store
        self._cache = CachedS3(connect_timeout=1.5, read_timeout=1.0)

    @property
    def _store_key(self) -> tuple[str, str, str, str, str, bool, int] | None:
        return self._cache.key

    def _get_s3(self) -> S3:
        return self._cache.get(self.settings)

    def close(self) -> None:
        self._cache.close()

    def probe(self) -> ProbeResult:
        def _check() -> ProbeResult:
            if self._injected_store is not None:
                store = self._injected_store
                store._require_endpoint()
                s3_cfg = store.s3_settings
                if isinstance(s3_cfg, S3) and not getattr(store, "_has_injected_client", False):
                    return s3_cfg.probe(name=self.name)
                started = time.perf_counter()
                store.client.head_bucket(Bucket=s3_cfg.bucket)
                return ProbeResult(
                    name=self.name,
                    ok=True,
                    detail="ok",
                    duration_ms=(time.perf_counter() - started) * 1000,
                )
            return self._get_s3().probe(name=self.name)

        return _run_probe(self.name, _check, lambda exc: redact_s3_exception(exc, self.settings))

    def __call__(self) -> ProbeResult:
        return self.probe()


__all__ = [
    "GraphStoreCheck",
    "ObjectStorageCheck",
    "ProbeResult",
    "redact_postgres_exception",
    "redact_s3_exception",
]
