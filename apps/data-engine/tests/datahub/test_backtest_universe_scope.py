"""Focused tests verifying fail-closed universe scoping in backtest execution (#2022)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from data_engine.datahub import backtest as mod
from truealpha_contracts.strategy import DeclarativeSizingPolicy

pytestmark = pytest.mark.contract


def _scoped_definition() -> mod.DeclarativePanelStrategyDefinition:
    base = mod.load_strategy_definition()
    return mod.DeclarativePanelStrategyDefinition(
        strategy_id="test_scoped_backtest_v0",
        definition_version="1.0.0",
        universe="qqq",
        schedule=base.schedule,
        rank_metric="gppe_uniform_charge_v0",
        selection_count=5,
        execution=base.execution,
        transaction_cost=base.transaction_cost,
        total_return=base.total_return,
        sizing=DeclarativeSizingPolicy(
            rule_id="equal_weight_selected",
            empty_selection_behavior="retain_all_cash",
            quantization=base.sizing.quantization,
        ),
    )


def _setup_backtest_stubs(monkeypatch: pytest.MonkeyPatch, canonical_called: list[Any]) -> None:
    tick = datetime(2026, 6, 30, tzinfo=UTC)
    monkeypatch.setattr(mod, "deployed_code_identity", lambda *_a, **_k: "sha:test")
    monkeypatch.setattr(mod, "execution_rules", lambda *_a, **_k: {})
    monkeypatch.setattr(mod, "schedule_cutoffs", lambda *_a, **_k: [tick])

    class _FakeGateway:
        def __init__(self, _conn: Any) -> None:
            pass

        def market_value_vintages_at(self, _cutoff: datetime) -> dict[str, Any]:
            return {}

        def rows_at(self, _cutoff: datetime) -> list[tuple[str, ...]]:
            return [("issuer:outside-universe",)]

    monkeypatch.setattr(mod, "StrategyBacktestGateway", _FakeGateway)
    monkeypatch.setattr(
        mod,
        "canonical_history_issuers",
        lambda _conn, ids, **_k: canonical_called.append(ids) or SimpleNamespace(issuers=[], canonical_ids=set()),
    )


def test_backtest_fails_closed_when_scoped_universe_resolution_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    canonical_called: list[Any] = []
    _setup_backtest_stubs(monkeypatch, canonical_called)
    monkeypatch.setattr(
        mod,
        "universe_issuers",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("db lookup broken")),
    )

    with pytest.raises(RuntimeError, match="failed to resolve scoped universe 'qqq'"):
        mod.run_core_strategy_backtest(
            SimpleNamespace(),  # type: ignore[arg-type]
            tick=datetime(2026, 6, 30, tzinfo=UTC),
            definition=_scoped_definition(),
        )
    assert canonical_called == []


def test_backtest_fails_closed_when_scoped_universe_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    canonical_called: list[Any] = []
    _setup_backtest_stubs(monkeypatch, canonical_called)
    monkeypatch.setattr(mod, "universe_issuers", lambda *_a, **_k: [])

    with pytest.raises(mod.BacktestPending, match="scoped universe 'qqq' resolved to 0 issuers"):
        mod.run_core_strategy_backtest(
            SimpleNamespace(),  # type: ignore[arg-type]
            tick=datetime(2026, 6, 30, tzinfo=UTC),
            definition=_scoped_definition(),
        )
    assert canonical_called == []
