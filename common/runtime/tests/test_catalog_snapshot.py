"""Focused tests for vendored truealpha_tools.catalog_snapshot (#515)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from truealpha_tools import catalog_snapshot as cs

pytestmark = pytest.mark.gate


def _snapshot(*columns: cs.CatalogColumn, schema_grants: tuple[cs.CatalogGrant, ...] = ()) -> cs.CatalogSnapshot:
    return cs.CatalogSnapshot(
        format=1,
        relations=(
            cs.CatalogRelation(
                schema_name="mart",
                name="served_head",
                kind="table",
                columns=columns,
            ),
        ),
        checks=(),
        grants=schema_grants,
    )


def test_dropped_column_blocks_in_compare_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    older = _snapshot(
        cs.CatalogColumn(name="universe_id", type="text", not_null=True),
        cs.CatalogColumn(name="freshness", type="text", not_null=False),
    )
    newer = _snapshot(
        cs.CatalogColumn(name="universe_id", type="text", not_null=True),
    )

    lost, review = cs.compare_catalogs(older, newer)
    assert lost == ("lost column mart.served_head.freshness",)
    assert review == ()

    snap_file = tmp_path / "base.snapshot.json"
    snap_file.write_text(json.dumps(older.to_dict()), encoding="utf-8")
    monkeypatch.setattr(cs, "_read_database", lambda _url, _timeout, _fn: newer)

    rc = cs.main(["--database-url", "postgresql://postgres@127.0.0.1:5432/test", "--against", str(snap_file), "--json"])
    assert rc == cs.EXIT_BLOCKED
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["rollback_class"] == "C"
    assert payload["is_blocking"] is True
    assert payload["catalog_lost"] == ["lost column mart.served_head.freshness"]
    assert "lost column mart.served_head.freshness" in captured.err


def test_additive_nullable_column_passes_and_non_default_not_null_blocks() -> None:
    older = _snapshot(cs.CatalogColumn(name="id", type="bigint", not_null=True))
    safe = _snapshot(
        cs.CatalogColumn(name="id", type="bigint", not_null=True),
        cs.CatalogColumn(name="note", type="text", not_null=False),
    )
    assert cs.compare_catalogs(older, safe) == ((), ())

    unsafe = _snapshot(
        cs.CatalogColumn(name="id", type="bigint", not_null=True),
        cs.CatalogColumn(name="required_col", type="text", not_null=True),
    )
    lost, _review = cs.compare_catalogs(older, unsafe)
    assert lost == ("new NOT NULL column without default mart.served_head.required_col",)


def test_type_change_and_schema_revoke_block() -> None:
    grant = cs.CatalogGrant(kind="schema", schema_name="mart", role="mart_readonly", privilege="USAGE")
    older = _snapshot(
        cs.CatalogColumn(name="age_hours", type="numeric", not_null=False),
        schema_grants=(grant,),
    )
    newer = _snapshot(
        cs.CatalogColumn(name="age_hours", type="text", not_null=False),
        schema_grants=(),
    )
    lost, review = cs.compare_catalogs(older, newer)
    assert lost == (
        "type of mart.served_head.age_hours: numeric -> text",
        "revoked USAGE on schema mart from mart_readonly",
    )
    assert review == ()
