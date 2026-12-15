"""Shared PostgreSQL connection pools across runtime readers and services."""

from __future__ import annotations

import atexit
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from infra2_sdk.storage import Postgres
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

_ORIG_PSYCOPG_CONNECT = psycopg.connect
_DEFAULT_POOL_CHECK = ConnectionPool.check_connection
_POOL_LOCK = threading.Lock()
_POOLS: dict[tuple[str, bool], ConnectionPool[Any]] = {}


def _normalize_dsn(dsn: str) -> str:
    return Postgres(url=dsn).dsn


def _get_pool(
    dsn: str, *, use_dict_row: bool, connect_timeout: int, pool_timeout: float | None = None
) -> ConnectionPool[Any]:
    normalized_dsn = _normalize_dsn(dsn)
    key = (normalized_dsn, use_dict_row)
    with _POOL_LOCK:
        pool = _POOLS.get(key)
        if pool is None:
            kwargs: dict[str, Any] = {"connect_timeout": connect_timeout}
            if use_dict_row:
                kwargs["row_factory"] = dict_row
            effective_timeout = float(connect_timeout) if pool_timeout is None else float(pool_timeout)
            pool = ConnectionPool(
                normalized_dsn,
                min_size=0,
                max_size=8,
                timeout=effective_timeout,
                kwargs=kwargs,
                check=getattr(ConnectionPool, "check_connection", _DEFAULT_POOL_CHECK),
                open=True,
            )
            _POOLS[key] = pool
        return pool


def close_pools() -> None:
    """Close all open PostgreSQL connection pools cleanly."""
    with _POOL_LOCK:
        pools = list(_POOLS.values())
        _POOLS.clear()
    for pool in pools:
        pool.close()


atexit.register(close_pools)


def _is_unpatched_connect(fn: Any) -> bool:
    return fn is _ORIG_PSYCOPG_CONNECT or getattr(fn, "_real_connect", None) is _ORIG_PSYCOPG_CONNECT


@contextmanager
def pooled_connection(
    dsn: str,
    *,
    connect_timeout: int = 5,
    pool_timeout: float | None = None,
    use_dict_row: bool = True,
    connect_fn: Any = None,
    force_direct: bool = False,
) -> Iterator[psycopg.Connection[Any]]:
    """Yield a pooled PostgreSQL connection, falling back to direct connect when monkeypatched or overridden."""
    connector = connect_fn or psycopg.connect
    if force_direct or not _is_unpatched_connect(psycopg.connect) or not _is_unpatched_connect(connector):
        kwargs: dict[str, Any] = {}
        if use_dict_row:
            kwargs["row_factory"] = dict_row
        if _is_unpatched_connect(connector) and _is_unpatched_connect(psycopg.connect):
            with Postgres(url=dsn, connect_timeout=float(connect_timeout)).connect(**kwargs) as conn:
                yield conn
            return
        kwargs["connect_timeout"] = connect_timeout
        with connector(dsn, **kwargs) as conn:
            yield conn
        return
    pool = _get_pool(dsn, use_dict_row=use_dict_row, connect_timeout=connect_timeout, pool_timeout=pool_timeout)
    conn_ctx = pool.connection(timeout=pool_timeout) if pool_timeout is not None else pool.connection()
    with conn_ctx as conn, conn.transaction():
        yield conn
