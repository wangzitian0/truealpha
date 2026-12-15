"""Role-scoped PostgreSQL helpers for `llm-service`."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Literal

import psycopg
from infra2_sdk.storage import Postgres
from psycopg.rows import dict_row
from truealpha_runtime.access import AccessContext
from truealpha_runtime.checks import ObjectStorageCheck

from llm_service.config import settings

DatabaseRole = Literal["app_runtime", "mart_readonly", "app_ops_reader"]
_ALLOWED_ROLES: frozenset[str] = frozenset({"app_runtime", "mart_readonly", "app_ops_reader"})
_STATEMENT_TIMEOUT = "5s"
_S3_CHECK_LOCK = threading.Lock()
_OBJECT_STORAGE_CHECK: ObjectStorageCheck | None = None


def get_object_storage_check(runtime_settings: Any = None) -> ObjectStorageCheck:
    """Return the process-wide singleton ObjectStorageCheck so health and ops share one S3 client."""
    global _OBJECT_STORAGE_CHECK
    cfg = settings if runtime_settings is None else runtime_settings
    with _S3_CHECK_LOCK:
        if _OBJECT_STORAGE_CHECK is None or _OBJECT_STORAGE_CHECK.settings is not cfg:
            if _OBJECT_STORAGE_CHECK is not None:
                _OBJECT_STORAGE_CHECK.close()
            _OBJECT_STORAGE_CHECK = ObjectStorageCheck(cfg)
        return _OBJECT_STORAGE_CHECK


def close_object_storage_check() -> None:
    """Close the singleton ObjectStorageCheck on service shutdown."""
    global _OBJECT_STORAGE_CHECK
    with _S3_CHECK_LOCK:
        check = _OBJECT_STORAGE_CHECK
        _OBJECT_STORAGE_CHECK = None
    if check is not None:
        check.close()


def close_pools() -> None:
    """Close all cached SDK PostgreSQL connection pools cleanly."""
    Postgres.close_pools()


@contextmanager
def _role_connection(
    *,
    database_url: str | None = None,
    connect_timeout: int | None = None,
    pool_timeout: float | None = None,
) -> Iterator[psycopg.Connection[dict[str, Any]]]:
    effective_connect_timeout = (
        settings.database_connect_timeout_seconds if connect_timeout is None else connect_timeout
    )
    with Postgres(
        url=database_url or settings.database_url,
        connect_timeout=float(effective_connect_timeout),
        pool_timeout=pool_timeout,
    ).connection(
        row_factory=dict_row,
        timeout=pool_timeout,
        direct=database_url is not None,
    ) as conn:
        yield conn


def with_role_client[T](
    role: DatabaseRole,
    fn: Callable[[psycopg.Cursor[dict[str, Any]]], T],
    *,
    database_url: str | None = None,
    statement_timeout: str = _STATEMENT_TIMEOUT,
    connect_timeout: int | None = None,
    pool_timeout: float | None = None,
) -> T:
    """Run `fn(cursor)` on a connection holding `role` for this transaction."""
    if role not in _ALLOWED_ROLES:
        raise ValueError(f"unsupported database role: {role}")
    with _role_connection(
        database_url=database_url,
        connect_timeout=connect_timeout,
        pool_timeout=pool_timeout,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute(f"set local role {role}")  # noqa: S608 — role checked against closed literal set
            cur.execute("select set_config('statement_timeout', %s, true)", (statement_timeout,))
            return fn(cur)


def with_app_runtime[T](
    fn: Callable[[psycopg.Cursor[dict[str, Any]]], T],
    *,
    database_url: str | None = None,
) -> T:
    return with_role_client("app_runtime", fn, database_url=database_url)


def with_mart_readonly[T](
    fn: Callable[[psycopg.Cursor[dict[str, Any]]], T],
    *,
    database_url: str | None = None,
) -> T:
    return with_role_client("mart_readonly", fn, database_url=database_url)


def with_ops_reader[T](
    fn: Callable[[psycopg.Cursor[dict[str, Any]]], T],
    *,
    database_url: str | None = None,
    statement_timeout: str = _STATEMENT_TIMEOUT,
    connect_timeout: int | None = None,
    pool_timeout: float | None = None,
) -> T:
    return with_role_client(
        "app_ops_reader",
        fn,
        database_url=database_url,
        statement_timeout=statement_timeout,
        connect_timeout=connect_timeout,
        pool_timeout=pool_timeout,
    )


def with_owner_scoped_runtime[T](
    context: AccessContext,
    fn: Callable[[psycopg.Cursor[dict[str, Any]]], T],
    *,
    database_url: str | None = None,
) -> T:
    """Run `fn(cursor)` under `app_runtime` with transaction-local tenant/principal RLS GUCs."""
    with _role_connection(database_url=database_url) as conn:
        with conn.cursor() as cur:
            cur.execute("set local role app_runtime")
            cur.execute("select set_config('statement_timeout', %s, true)", (_STATEMENT_TIMEOUT,))
            cur.execute("select set_config('truealpha.tenant_id', %s, true)", (context.tenant_id,))
            cur.execute("select set_config('truealpha.principal_id', %s, true)", (context.principal_id,))
            return fn(cur)


__all__ = [
    "DatabaseRole",
    "close_object_storage_check",
    "close_pools",
    "get_object_storage_check",
    "with_app_runtime",
    "with_mart_readonly",
    "with_ops_reader",
    "with_owner_scoped_runtime",
    "with_role_client",
]
