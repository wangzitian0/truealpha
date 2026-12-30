"""PostgreSQL catalog snapshot writer and backward-compatibility comparator.

Vendored from ``infra2-sdk`` ``55f41fb:src/infra2_sdk/_schema_gate.py`` (#515) so
``db/check_migration_compat.sh`` keeps comparing raw-SQL migration chains across
releases after ``--write-snapshot`` / ``--against`` were removed from the SDK CLI.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import Any, Literal

import psycopg
from infra2_sdk._core import (
    ContractModel,
    ceil_min_one,
    merge_postgres_options,
    normalize_postgres_dsn,
    redact_value,
    validate_positive_float,
)

EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_NOT_EVALUATED = 3

ROLLBACK_CLASS_A = "A"
ROLLBACK_CLASS_C = "C"

_DEFAULT_TIMEOUT_SECONDS = 5.0

_OWNED_BY_EXTENSION_SQL = (
    "EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = '{catalog}'::regclass "
    "AND d.objid = {oid} AND d.deptype = 'e')"
)
_USER_SCHEMA_SQL = "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_%'"

_CATALOG_RELATIONS_SQL = f"""
SELECT n.nspname, c.relname, c.relkind::text, a.attname,
       format_type(a.atttypid, a.atttypmod), a.attnotnull,
       COALESCE(pg_get_expr(d.adbin, d.adrelid),
                CASE WHEN a.attidentity <> '' THEN 'GENERATED AS IDENTITY' END, '')
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE c.relkind IN ('r', 'p', 'v', 'm')
  AND {_USER_SCHEMA_SQL}
  AND c.relname <> 'alembic_version'
  AND NOT {_OWNED_BY_EXTENSION_SQL.format(catalog="pg_class", oid="c.oid")}
ORDER BY n.nspname, c.relname, a.attnum;
"""

_CATALOG_CHECKS_SQL = f"""
SELECT n.nspname, c.relname, k.conname, pg_get_constraintdef(k.oid)
FROM pg_constraint k
JOIN pg_class c ON c.oid = k.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE k.contype = 'c'
  AND c.relkind IN ('r', 'p')
  AND {_USER_SCHEMA_SQL}
  AND c.relname <> 'alembic_version'
  AND NOT {_OWNED_BY_EXTENSION_SQL.format(catalog="pg_class", oid="c.oid")}
ORDER BY n.nspname, c.relname, k.conname;
"""

_CATALOG_GRANTS_SQL = f"""
SELECT 'schema', n.nspname, '', COALESCE(g.rolname, 'PUBLIC'), x.privilege_type
FROM pg_namespace n
CROSS JOIN LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) x
LEFT JOIN pg_roles g ON g.oid = x.grantee
WHERE {_USER_SCHEMA_SQL}
UNION ALL
SELECT CASE c.relkind WHEN 'v' THEN 'view' WHEN 'm' THEN 'matview' ELSE 'table' END,
       n.nspname, c.relname, COALESCE(g.rolname, 'PUBLIC'), x.privilege_type
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) x
LEFT JOIN pg_roles g ON g.oid = x.grantee
WHERE c.relkind IN ('r', 'p', 'v', 'm')
  AND {_USER_SCHEMA_SQL}
  AND c.relname <> 'alembic_version'
  AND NOT {_OWNED_BY_EXTENSION_SQL.format(catalog="pg_class", oid="c.oid")}
ORDER BY 1, 2, 3, 4, 5;
"""

_RELKIND_NAMES: dict[str, Literal["table", "view", "matview"]] = {
    "r": "table",
    "p": "table",
    "v": "view",
    "m": "matview",
}
_KIND_LABELS = {
    "table": "table",
    "view": "view",
    "matview": "materialized view",
    "schema": "schema",
}


class GateNotEvaluated(RuntimeError):
    """Raised when the catalog snapshot cannot be read, written, or parsed."""


class CatalogColumn(ContractModel):
    name: str
    type: str
    not_null: bool = False
    default: str = ""


class CatalogRelation(ContractModel):
    schema_name: str
    name: str
    kind: Literal["table", "view", "matview"]
    columns: tuple[CatalogColumn, ...] = ()


class CatalogCheck(ContractModel):
    schema_name: str
    table_name: str
    name: str
    definition: str


class CatalogGrant(ContractModel):
    kind: Literal["schema", "table", "view", "matview"]
    schema_name: str
    object_name: str = ""
    role: str
    privilege: str


class CatalogSnapshot(ContractModel):
    """Database catalog at one point: tables, views, columns, CHECK constraints, grants."""

    format: Literal[1]
    relations: tuple[CatalogRelation, ...]
    checks: tuple[CatalogCheck, ...]
    grants: tuple[CatalogGrant, ...]


def _read_catalog(cur: Any) -> CatalogSnapshot:
    cur.execute("SET search_path TO pg_catalog")
    cur.execute(_CATALOG_RELATIONS_SQL)
    relations: dict[tuple[str, str], tuple[Literal["table", "view", "matview"], list[CatalogColumn]]] = {}
    for schema_name, rel_name, relkind, col_name, col_type, not_null, default in cur.fetchall():
        key = (str(schema_name), str(rel_name))
        columns = relations.setdefault(key, (_RELKIND_NAMES[str(relkind)], []))[1]
        if col_name is not None:
            columns.append(
                CatalogColumn(
                    name=str(col_name),
                    type=str(col_type),
                    not_null=bool(not_null),
                    default=str(default or ""),
                )
            )
    cur.execute(_CATALOG_CHECKS_SQL)
    checks = tuple(
        CatalogCheck(
            schema_name=str(schema_name),
            table_name=str(table_name),
            name=str(name),
            definition=str(definition),
        )
        for schema_name, table_name, name, definition in cur.fetchall()
    )
    cur.execute(_CATALOG_GRANTS_SQL)
    grants = tuple(
        CatalogGrant(
            kind=kind,
            schema_name=str(schema_name),
            object_name=str(object_name),
            role=str(role),
            privilege=str(privilege),
        )
        for kind, schema_name, object_name, role, privilege in cur.fetchall()
    )
    return CatalogSnapshot(
        format=1,
        relations=tuple(
            CatalogRelation(schema_name=schema_name, name=rel_name, kind=kind, columns=tuple(columns))
            for (schema_name, rel_name), (kind, columns) in relations.items()
        ),
        checks=checks,
        grants=grants,
    )


def load_catalog_snapshot(path: str | Path) -> CatalogSnapshot:
    """Read a snapshot file written by ``write_catalog_snapshot``."""
    try:
        snapshot = CatalogSnapshot.model_validate_json(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GateNotEvaluated(f"snapshot {path} cannot be read: {exc}") from None
    if not snapshot.relations:
        raise GateNotEvaluated(f"snapshot {path} holds no table or view: it compares nothing")
    return snapshot


def compare_catalogs(
    older: CatalogSnapshot,
    newer: CatalogSnapshot,
    *,
    ignore_tables: Collection[tuple[str, str]] = (),
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return ``(lost, review)`` describing what the release of ``older`` loses on ``newer``."""
    ignored = {(str(s), str(t)) for s, t in ignore_tables}

    def relations(snapshot: CatalogSnapshot) -> dict[tuple[str, str], CatalogRelation]:
        return {
            (r.schema_name, r.name): r
            for r in snapshot.relations
            if (r.schema_name, r.name) not in ignored
        }

    before, after = relations(older), relations(newer)
    lost: list[str] = []
    review: list[str] = []
    gone: set[tuple[str, str]] = set()
    for key, old in sorted(before.items()):
        new = after.get(key)
        name = f"{key[0]}.{key[1]}"
        if new is None or new.kind != old.kind:
            gone.add(key)
            lost.append(f"lost {_KIND_LABELS[old.kind]} {name}")
            continue
        new_columns = {c.name: c for c in new.columns}
        for column in old.columns:
            now = new_columns.get(column.name)
            if now is None:
                lost.append(f"lost column {name}.{column.name}")
            elif now.type != column.type:
                lost.append(f"type of {name}.{column.name}: {column.type} -> {now.type}")
            elif now.not_null and not now.default and not (column.not_null and not column.default):
                review.append(f"{name}.{column.name} now needs a value (NOT NULL, no default)")
        if old.kind == "table":
            old_columns = {c.name for c in old.columns}
            lost.extend(
                f"new NOT NULL column without default {name}.{c.name}"
                for c in new.columns
                if c.name not in old_columns and c.not_null and not c.default
            )
    old_checks = {(c.schema_name, c.table_name, c.name): c.definition for c in older.checks}
    for check in newer.checks:
        key = (check.schema_name, check.table_name)
        if key in ignored or key in gone:
            continue
        previous = old_checks.get((*key, check.name))
        if previous != check.definition:
            state = "is new" if previous is None else "changed"
            review.append(f"CHECK {check.name} of {key[0]}.{key[1]} {state}")
    still_granted = {(g.kind, g.schema_name, g.object_name, g.role, g.privilege) for g in newer.grants}
    for grant in older.grants:
        if (grant.schema_name, grant.object_name) in ignored | gone:
            continue
        if (grant.kind, grant.schema_name, grant.object_name, grant.role, grant.privilege) in still_granted:
            continue
        target = grant.schema_name if grant.kind == "schema" else f"{grant.schema_name}.{grant.object_name}"
        (lost if grant.kind == "schema" else review).append(
            f"revoked {grant.privilege} on {_KIND_LABELS[grant.kind]} {target} from {grant.role}"
        )
    return tuple(lost), tuple(review)


def _read_database[T](database_url: str, connect_timeout: float, read: Callable[[Any], T]) -> T:
    dsn = normalize_postgres_dsn(database_url)
    timeout_arg = ceil_min_one(connect_timeout)
    target_dsn, opts = merge_postgres_options(
        dsn,
        f"-c statement_timeout={timeout_arg * 1000}",
        "-c default_transaction_read_only=on",
    )
    try:
        conn = psycopg.connect(target_dsn, connect_timeout=timeout_arg, options=opts)
    except Exception as exc:  # noqa: BLE001
        raise GateNotEvaluated(redact_value(exc, extra_secrets=(database_url, dsn))) from None
    try:
        with conn, conn.cursor() as cur:
            return read(cur)
    except Exception as exc:  # noqa: BLE001
        raise GateNotEvaluated(redact_value(exc, extra_secrets=(database_url, dsn))) from None


def write_catalog_snapshot(
    database_url: str,
    path: str | Path,
    *,
    connect_timeout: float = _DEFAULT_TIMEOUT_SECONDS,
) -> CatalogSnapshot:
    """Read the catalog of ``database_url`` and write it to ``path`` as JSON."""
    connect_timeout = validate_positive_float(connect_timeout, label="connect_timeout")
    if not database_url.strip():
        raise GateNotEvaluated("DATABASE_URL is required")
    snapshot = _read_database(database_url, connect_timeout, _read_catalog)
    if not snapshot.relations:
        raise GateNotEvaluated("the database holds no user table or view: a snapshot of nothing compares nothing")
    try:
        Path(path).write_text(json.dumps(snapshot.to_dict(), indent=1, sort_keys=True) + "\n", encoding="utf-8")
    except OSError as exc:
        raise GateNotEvaluated(f"snapshot {path} cannot be written: {exc}") from None
    return snapshot


def _qualified_table(name: str, *, default_schema: str = "public") -> tuple[str, str]:
    raw = name.strip()
    if "." in raw:
        schema, table = raw.split(".", 1)
        return schema.strip(), table.strip()
    return default_schema, raw


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m truealpha_tools.catalog_snapshot")
    parser.add_argument(
        "--database-url",
        "--db-url",
        dest="database_url",
        default=os.environ.get("DATABASE_URL", ""),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="Connection and statement timeout in seconds (default: 15.0)",
    )
    parser.add_argument(
        "--ignore-table",
        action="append",
        dest="ignore_tables",
        default=[],
        metavar="SCHEMA.TABLE",
        help="Table that the gate does not compare (repeatable)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--write-snapshot",
        type=Path,
        default=None,
        metavar="FILE",
        help="Write the catalog of the database to FILE and exit; compare nothing",
    )
    mode.add_argument(
        "--against",
        type=Path,
        default=None,
        metavar="FILE",
        help="Snapshot of the older release: block when the database lost what it holds",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.write_snapshot is not None:
        try:
            snapshot = write_catalog_snapshot(args.database_url, args.write_snapshot, connect_timeout=args.timeout)
        except (RuntimeError, ValueError) as exc:
            print(redact_value(exc, extra_secrets=(args.database_url,)), file=sys.stderr)
            return EXIT_NOT_EVALUATED
        print(
            f"SNAPSHOT: {args.write_snapshot} relations={len(snapshot.relations)} "
            f"checks={len(snapshot.checks)} grants={len(snapshot.grants)}"
        )
        return EXIT_OK

    if not args.database_url:
        print("DATABASE_URL is required", file=sys.stderr)
        return EXIT_NOT_EVALUATED
    try:
        older = load_catalog_snapshot(args.against)
        newer = _read_database(args.database_url, validate_positive_float(args.timeout, label="timeout"), _read_catalog)
        lost, review = compare_catalogs(
            older,
            newer,
            ignore_tables=[_qualified_table(name) for name in args.ignore_tables],
        )
    except (GateNotEvaluated, RuntimeError, ValueError, OSError) as exc:
        print(redact_value(exc, extra_secrets=(args.database_url,)), file=sys.stderr)
        return EXIT_NOT_EVALUATED

    rollback_class = ROLLBACK_CLASS_C if lost else ROLLBACK_CLASS_A
    blocking_reason = "; ".join(lost)
    payload = {
        "rollback_class": rollback_class,
        "catalog_lost": list(lost),
        "catalog_review": list(review),
        "is_blocking": bool(lost),
        "blocking_reason": blocking_reason,
    }
    if args.as_json:
        print(json.dumps(payload, sort_keys=True))
    else:
        print(f"ROLLBACK_CLASS: {rollback_class}")
        for item in review:
            print(f"REVIEW: {item}")
    if lost:
        print(f"BLOCKED: {blocking_reason}", file=sys.stderr)
        return EXIT_BLOCKED
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
