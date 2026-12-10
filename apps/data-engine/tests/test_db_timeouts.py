"""Focused unit test verifying Postgres session timeouts on `data_engine.db.connect`."""

from __future__ import annotations

import psycopg
import pytest
from data_engine import db

pytestmark = pytest.mark.smoke


def test_db_connect_sets_lock_and_statement_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def _fake_connect(dsn: str, **kwargs: object) -> str:
        captured["dsn"] = dsn
        captured["kwargs"] = kwargs
        return "conn"

    monkeypatch.setattr(psycopg, "connect", _fake_connect)
    assert db.connect(autocommit=True) == "conn"
    kwargs = captured["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["options"] == "-c lock_timeout=30000 -c statement_timeout=600000"
    assert kwargs["autocommit"] is True
