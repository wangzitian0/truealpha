"""The one way data-engine opens a Postgres connection.

Every module of `src` opens its connection here. This function reads `settings.database_url`
and sets `connect_timeout`, so a database that does not answer fails after
`settings.database_connect_timeout_seconds` instead of waiting without a limit.
"""

import psycopg
from infra2_sdk.storage import Postgres

from data_engine.config import settings


def connect(*, autocommit: bool = False) -> psycopg.Connection:
    return Postgres(
        url=settings.database_url,
        connect_timeout=float(settings.database_connect_timeout_seconds),
    ).connect(
        options="-c lock_timeout=30000 -c statement_timeout=600000",
        autocommit=autocommit,
    )
