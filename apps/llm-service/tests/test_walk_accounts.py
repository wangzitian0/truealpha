"""A boot writes the walk accounts only in a Preview (#2051): never a Staging or production account."""

from __future__ import annotations

from typing import Any

import bcrypt
import pytest
from llm_service.config import Settings
from llm_service.services.walk_accounts import ensure_walk_accounts

pytestmark = pytest.mark.gate

WALK_ENV = {
    "ta_email": "walk-admin@preview.invalid",
    "ta_member_email": "walk-member@preview.invalid",
    "ta_password": "a-password-of-one-check",
}


class _Conn:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def __enter__(self) -> _Conn:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...]) -> None:
        self.calls.append((sql, params))


@pytest.mark.parametrize(
    ("environment", "values", "written"),
    [
        ("branch-main", WALK_ENV, 2),
        ("staging", WALK_ENV, 0),
        ("production", WALK_ENV, 0),
        ("branch-main", {**WALK_ENV, "ta_password": "short"}, 0),
        ("branch-main", {**WALK_ENV, "ta_member_email": ""}, 0),
    ],
)
def test_a_boot_writes_the_walk_accounts_only_in_a_preview(
    environment: str, values: dict[str, str], written: int
) -> None:
    conns: list[_Conn] = []

    def connect(*_a: object, **_k: object) -> _Conn:
        conns.append(_Conn())
        return conns[-1]

    settings = Settings(_env_file=None, environment=environment, **values)
    assert ensure_walk_accounts(settings, connect=connect) == written
    if not written:
        assert conns == [], "no connection outside a Preview or without the three values"
        return
    credentials = [params for sql, params in conns[0].calls if "principal_credentials" in sql]
    assert [(email, kind) for (_pid, email, _hash), kind in zip(credentials, ("administrator", "member"))] == [
        (values["ta_email"], "administrator"),
        (values["ta_member_email"], "member"),
    ]
    for _pid, _email, hashed in credentials:
        assert bcrypt.checkpw(values["ta_password"].encode(), hashed.encode())
