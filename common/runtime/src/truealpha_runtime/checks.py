from __future__ import annotations

import time
from collections.abc import Callable

from infra2_sdk.service import ProbeResult
from infra2_sdk.storage import S3, Postgres
from infra2_sdk.telemetry import redact

from truealpha_runtime.config import RuntimeSettings
from truealpha_runtime.db_pool import pooled_connection
from truealpha_runtime.storage import S3RawObjectStore


def redact_postgres_exception(exc: Exception, *, database_url: str, connect_timeout_seconds: int = 5) -> str:
    """Scrub credentials from a PostgreSQL exception using SDK telemetry redaction."""
    try:
        postgres = Postgres(url=database_url, connect_timeout=float(connect_timeout_seconds))
    except Exception:  # noqa: BLE001
        return type(exc).__name__
    return redact(exc, extra_secrets=(postgres.url,))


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


class DatabaseCheck:
    name = "database"

    def __init__(self, settings: RuntimeSettings) -> None:
        self.settings = settings

    def probe(self) -> ProbeResult:
        started = time.perf_counter()

        def _check() -> ProbeResult:
            with pooled_connection(
                self.settings.database_url,
                connect_timeout=self.settings.database_connect_timeout_seconds,
                use_dict_row=False,
            ) as connection:
                connection.execute("select 1").fetchone()
            return ProbeResult(
                name=self.name,
                ok=True,
                detail="ok",
                duration_ms=(time.perf_counter() - started) * 1000,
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


_ALLOWED_GRAPH_ROLES: frozenset[str] = frozenset({"app_ops_reader"})


class GraphStoreCheck:
    name = "graph_store"

    def __init__(self, settings: RuntimeSettings, *, role: str | None = None) -> None:
        if role is not None and role not in _ALLOWED_GRAPH_ROLES:
            raise ValueError(f"unsupported graph store database role: {role}")
        self.settings = settings
        self._role = role

    def probe(self) -> ProbeResult:
        started = time.perf_counter()

        def _check() -> ProbeResult:
            with pooled_connection(
                self.settings.database_url,
                connect_timeout=self.settings.database_connect_timeout_seconds,
                use_dict_row=False,
            ) as connection:
                if self._role is not None:
                    connection.execute(f"set local role {self._role}")  # noqa: S608 — role checked against closed literal set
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


class ObjectStorageCheck:
    name = "object_storage"

    def __init__(self, settings: RuntimeSettings, *, store: S3RawObjectStore | None = None) -> None:
        self.settings = settings
        self._injected_store = store
        self._store: S3RawObjectStore | None = None
        self._store_key: tuple[str | None, str, str, str] | None = None

    def _get_store(self) -> S3RawObjectStore:
        if self._injected_store is not None:
            return self._injected_store
        key = (
            self.settings.s3_endpoint,
            self.settings.s3_access_key,
            self.settings.s3_secret_key.get_secret_value(),
            self.settings.s3_bucket,
        )
        if self._store is None or self._store_key != key:
            self._store = S3RawObjectStore(self.settings)
            self._store_key = key
        return self._store

    def probe(self) -> ProbeResult:
        def _check() -> ProbeResult:
            store = self._get_store()
            store._require_endpoint()
            s3_cfg = store.s3_settings
            if isinstance(s3_cfg, S3) and not store._has_injected_client:
                return s3_cfg.probe(name=self.name)
            started = time.perf_counter()
            store.client.head_bucket(Bucket=s3_cfg.bucket)
            return ProbeResult(
                name=self.name,
                ok=True,
                detail="ok",
                duration_ms=(time.perf_counter() - started) * 1000,
            )

        def _redact_s3(exc: Exception) -> str:
            secrets = tuple(
                v
                for v in (
                    self.settings.s3_access_key.strip(),
                    self.settings.s3_secret_key.get_secret_value().strip(),
                )
                if v
            )
            return redact(exc, extra_secrets=secrets)

        return _run_probe(self.name, _check, _redact_s3)

    def __call__(self) -> ProbeResult:
        return self.probe()


__all__ = [
    "DatabaseCheck",
    "GraphStoreCheck",
    "ObjectStorageCheck",
    "ProbeResult",
    "redact_postgres_exception",
]
