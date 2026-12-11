"""Create the walk accounts of a Preview at boot (#2051).

A Preview database starts empty: the boot applies the schema, and no migration creates an
account. The hook `walk_tree` logs in as an administrator and as a member. infra2 gives each
Preview check new values of `TA_EMAIL`, `TA_MEMBER_EMAIL` and `TA_PASSWORD`, and the same
values to the hook. This module writes the two accounts only in a Preview, so a Staging or
production account never changes.
"""

from __future__ import annotations

from typing import Any

import bcrypt
import psycopg
from infra2_sdk.config import EnvironmentTier
from infra2_sdk.storage import Postgres

_ORIG_PSYCOPG_CONNECT = psycopg.connect

WALK_TENANT_ID = "tenant:preview-walk"
MIN_PASSWORD_LENGTH = 12


def walk_accounts(settings: Any) -> tuple[tuple[str, str, str], ...]:
    """The (principal_id, email, principal_kind) rows that this boot writes; empty when none."""
    if settings.environment_tier is not EnvironmentTier.PREVIEW:
        return ()
    password = settings.ta_password.get_secret_value()
    if not (settings.ta_email and settings.ta_member_email) or len(password) < MIN_PASSWORD_LENGTH:
        return ()
    return (
        ("principal:preview-walk:admin", settings.ta_email, "administrator"),
        ("principal:preview-walk:member", settings.ta_member_email, "member"),
    )


def ensure_walk_accounts(settings: Any, *, connect: Any = psycopg.connect) -> int:
    """Write the walk accounts of a Preview; return how many it wrote."""
    rows = walk_accounts(settings)
    if not rows:
        return 0
    password = settings.ta_password.get_secret_value().encode("utf-8")
    hashed = bcrypt.hashpw(password, bcrypt.gensalt(rounds=10)).decode("ascii")
    # A Preview DATABASE_URL is the owner of its own database (db/apply_migrations.sh).
    conn_cm = (
        Postgres(
            url=settings.database_url,
            connect_timeout=float(settings.database_connect_timeout_seconds),
        ).connect()
        if connect is _ORIG_PSYCOPG_CONNECT and psycopg.connect is _ORIG_PSYCOPG_CONNECT
        else connect(settings.database_url, connect_timeout=settings.database_connect_timeout_seconds)
    )
    with conn_cm as conn:
        conn.execute("insert into app.tenants (tenant_id) values (%s) on conflict do nothing", (WALK_TENANT_ID,))
        for principal_id, email, kind in rows:
            conn.execute(
                "insert into app.principals (principal_id, tenant_id, principal_kind) values (%s, %s, %s) "
                "on conflict (principal_id) do nothing",
                (principal_id, WALK_TENANT_ID, kind),
            )
            conn.execute(
                "insert into app.principal_credentials (principal_id, email, hashed_password) values (%s, %s, %s) "
                "on conflict (principal_id) do update set email = excluded.email, "
                "hashed_password = excluded.hashed_password",
                (principal_id, email, hashed),
            )
    return len(rows)
