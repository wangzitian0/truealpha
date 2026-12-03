"""Shared PostgreSQL connection pools across runtime readers and services."""

from __future__ import annotations

import atexit
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

_ORIG_PSYCOPG_CONNECT = psycopg.connect
_POOL_LOCK = threading.Lock()
_POOLS: dict[tuple[str, bool], ConnectionPool[Any]] = {}


def _get_pool(dsn: str, *, use_dict_row: bool, connect_timeout: int) -> ConnectionPool[Any]:
    key = (dsn, use_dict_row)
    with _POOL_LOCK:
        pool = _POOLS.get(key)
        if pool is None:
            kwargs: dict[str, Any] = {"connect_timeout": connect_timeout}
            if use_dict_row:
                kwargs["row_factory"] = dict_row
            pool = ConnectionPool(
                dsn,
                min_size=0,
                max_size=8,
                timeout=float(connect_timeout),
                kwargs=kwargs,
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


@contextmanager
def pooled_connection(
    dsn: str,
    *,
    connect_timeout: int = 5,
    use_dict_row: bool = True,
    connect_fn: Any = None,
    force_direct: bool = False,
) -> Iterator[psycopg.Connection[Any]]:
    """Yield a pooled PostgreSQL connection, falling back to direct connect when monkeypatched or overridden."""
    connector = connect_fn or psycopg.connect
    if force_direct or psycopg.connect is not _ORIG_PSYCOPG_CONNECT or connector is not _ORIG_PSYCOPG_CONNECT:
        kwargs: dict[str, Any] = {"connect_timeout": connect_timeout}
        if use_dict_row:
            kwargs["row_factory"] = dict_row
        with connector(dsn, **kwargs) as conn:
            yield conn
        return
    pool = _get_pool(dsn, use_dict_row=use_dict_row, connect_timeout=connect_timeout)
    with pool.connection() as conn, conn.transaction():
        yield conn
