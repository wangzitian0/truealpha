"""Nightly backtest of the core strategy ``large_model_value_v0`` (#758, M3)."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import psycopg
from factors.backtest.corporate_actions import DividendEvent, SplitEvent, split_factor_between
from factors.backtest.engine import (
    BENCHMARK_RULE,
    CLAIM_CEILING,
    CLAIM_CEILING_TOTAL_RETURN,
    ENGINE_ID,
    PRICE_BASIS,
    Bar,
    Performance,
    PriceBook,
    Simulation,
    TargetPortfolio,
    Valuation,
    benchmark_rules,
    equal_weight_target,
    equal_weights,
    execution_rules,
    month_end_valuations,
    monthly_turnover,
    performance,
    simulate,
)
from factors.backtest.statistics import evaluate_backtest_statistics
from factors.composite.declarative_evaluator import evaluate_declarative_cutoff
from factors.composite.strategy_evaluator import IssuerInput, evaluate_cutoff
from factors.panel import IssuerClass
from infra2_sdk.config import EnvironmentTier
from truealpha_contracts.common import canonical_sha256
from truealpha_contracts.strategy import (
    DeclarativePanelStrategyDefinition,
    GoldenDecisionOutcome,
    LargeModelValueV0Definition,
    QuarterlyCutoffSchedule,
    StrategyDefinition,
)
from truealpha_runtime.config import is_deployed_tier, resolve_environment_tier

from data_engine.config import settings
from data_engine.datahub._helpers import safe_fetchone
from data_engine.datahub.market_prices import SPLIT_ADJUSTED, UNADJUSTED
from data_engine.datahub.price_series import (
    DailySeries,
    load_daily_dividends,
    load_daily_series,
    split_events_by_symbol,
)
from data_engine.datahub.risk_free import RiskFreeRate, risk_free_rate_at
from data_engine.datahub.standards.planner import universe_issuers
from data_engine.datahub.strategy_bridge import load_strategy_definition
from data_engine.datahub.strategy_history import (
    HistoryIssuer,
    canonical_history_issuers,
    is_schedule_cutoff,
    quarter_end_cutoffs,
)
from data_engine.strategy_backtest_gateway import (
    MarketValueVintage,
    StrategyBacktestGateway,
    combine_snapshot_ids,
    issuer_inputs_from_rows,
    snapshot_id_from_rows,
)

NOTIONAL_CAPITAL = Decimal("1000000")


@dataclass(frozen=True)
class NamedRateParameter:
    name: str
    series_id: str | None
    value: Decimal
    basis: str

    def payload(self) -> dict[str, str | None]:
        return {"name": self.name, "series_id": self.series_id, "value": str(self.value), "basis": self.basis}


SHARPE_RISK_FREE = NamedRateParameter(
    name="sharpe_risk_free_rate",
    series_id=None,
    value=Decimal(0),
    basis="declared zero rate: the Sharpe ratio is the mean daily return over its standard deviation",
)

LIMITATIONS = (
    "Price return only. No dividend source exists, so dividends are not included.",
    "The labor-efficiency factor uses the 3-month U.S. Treasury par yield of the last business day before each cutoff date.",
    "The universe is the issuers that hold strategy inputs today. Issuers that left earlier are absent: survivorship bias.",
    "Issuer class and ticker come from today's stored lineage, not from each cutoff.",
    "Each bar and each input uses its latest stored vintage. A later vendor restatement can change history.",
    "A session is any date with a bar of any universe symbol. No exchange calendar is applied.",
    "An input is admitted only when it is knowable before the cutoff's calendar date.",
)

_NO_CODE_IDENTITY = ("", "unknown")


def deployed_code_identity(environment: str, git_commit_sha: str) -> str:
    sha = (git_commit_sha or "").strip()
    try:
        tier = resolve_environment_tier(environment)
    except ValueError:
        tier = EnvironmentTier.PRODUCTION
    if is_deployed_tier(tier) and sha.lower() in _NO_CODE_IDENTITY:
        raise RuntimeError(
            f"the backtest refuses to run in {environment!r} without a code identity: GIT_COMMIT_SHA is {git_commit_sha!r}; the deployment must inject the release ref"
        )
    return sha


class BacktestPending(RuntimeError):
    """Data needed by the backtest is not yet present in this environment."""


class ShareBasisError(RuntimeError):
    """A winning share count predates a split that its close follows (#1270)."""


def schedule_cutoffs(connection: psycopg.Connection[Any], schedule: QuarterlyCutoffSchedule) -> list[datetime]:
    rows = connection.execute("select distinct cutoff_at from staging.strategy_backtest_inputs").fetchall()
    return require_contiguous_quarters(
        sorted({row[0].astimezone(UTC) for row in rows if is_schedule_cutoff(row[0], schedule)}), schedule
    )


def require_contiguous_quarters(cutoffs: Sequence[datetime], schedule: QuarterlyCutoffSchedule) -> list[datetime]:
    if not (found := sorted(cutoffs)):
        return []
    if missing := sorted(set(quarter_end_cutoffs(schedule, start=found[0], end=found[-1])) - set(found)):
        raise ValueError(
            f"the quarter-end cutoffs are not contiguous: {[c.isoformat() for c in missing]} are "
            f"missing between {found[0].isoformat()} and {found[-1].isoformat()}; run strategy_history_projection_pipeline"
        )
    return found


@dataclass(frozen=True)
class CutoffDecision:
    cutoff_at: datetime
    weights: Mapping[str, Decimal]
    selected: tuple[str, ...]
    eligible: int
    outcomes: Mapping[str, int]


def decide(
    cutoffs: Sequence[datetime],
    inputs_at: Callable[[datetime], Sequence[IssuerInput]],
    issuers: Mapping[str, HistoryIssuer],
    definition: StrategyDefinition,
    *,
    rate_at: Callable[[datetime], Decimal],
) -> list[CutoffDecision]:
    decisions: list[CutoffDecision] = []
    is_declarative = isinstance(definition, DeclarativePanelStrategyDefinition)
    for cutoff in cutoffs:
        inputs = [
            replace(
                item,
                issuer_class=IssuerClass(iss.operating_branch.value) if (iss := issuers.get(item.issuer_id)) else None,
            )
            for item in inputs_at(cutoff)
        ]
        if is_declarative:
            assert isinstance(definition, DeclarativePanelStrategyDefinition)
            evaluated: Sequence[Any] = evaluate_declarative_cutoff(
                inputs, definition=definition, cutoff_at=cutoff, risk_free_rate=rate_at(cutoff)
            )
        else:
            assert isinstance(definition, LargeModelValueV0Definition)
            evaluated = evaluate_cutoff(inputs, definition=definition, cutoff_at=cutoff, risk_free_rate=rate_at(cutoff))
        selected: list[str] = []
        tickers: list[str] = []
        evaluator_weights: list[Decimal] = []
        outcomes: Counter[str] = Counter()
        for decision in evaluated:
            reason_val = (
                decision.exclusion_reason.value
                if hasattr(decision.exclusion_reason, "value")
                else decision.exclusion_reason
            )
            outcomes[str(reason_val) if reason_val else decision.outcome.value] += 1
            if decision.outcome is not GoldenDecisionOutcome.SELECTED:
                continue
            if (issuer := issuers.get(decision.issuer_id)) is None:
                raise ValueError(f"{decision.issuer_id} is selected at {cutoff.isoformat()} without a listing")
            if decision.target_weight is None:
                raise ValueError(f"{decision.issuer_id} is selected at {cutoff.isoformat()} without a target_weight")
            tickers.append(issuer.ticker)
            selected.append(decision.issuer_id)
            evaluator_weights.append(decision.target_weight)
        weights = equal_weights(tickers, definition.sizing.quantization)
        if tickers and sorted(evaluator_weights) != sorted(weights.values()):
            raise ValueError(f"the evaluator weights {evaluator_weights} at {cutoff.isoformat()} are not 1/N")
        decisions.append(
            CutoffDecision(cutoff, weights, tuple(selected), sum(1 for item in evaluated if item.eligible), outcomes)
        )
    return decisions


def price_book(
    unadjusted: DailySeries,
    split_adjusted: DailySeries,
    *,
    dividends: Mapping[str, Sequence[DividendEvent]] | None = None,
) -> PriceBook:
    bars = {sym: {day: Bar(o, c) for day, (o, c) in unadjusted[sym].items()} for sym in sorted(unadjusted)}
    events = split_events_by_symbol(sorted(unadjusted), unadjusted, split_adjusted)
    div_events = tuple(ev for sym in sorted(dividends) for ev in dividends[sym]) if dividends is not None else ()
    return PriceBook(
        bars=bars,
        splits=tuple(ev for sym in sorted(events) for ev in events[sym]),
        dividends=div_events,
    )


def _cutoff_symbol_dates(
    decisions: Sequence[CutoffDecision], symbols_fn: Callable[[CutoffDecision], Iterable[str]]
) -> dict[str, tuple[date, ...]]:
    found: dict[str, list[date]] = {}
    for decision in decisions:
        cutoff_day = decision.cutoff_at.astimezone(UTC).date()
        for symbol in sorted(symbols_fn(decision)):
            found.setdefault(symbol, []).append(cutoff_day)
    return {symbol: tuple(days) for symbol, days in sorted(found.items())}


def selected_without_bars(decisions: Sequence[CutoffDecision], unadjusted: DailySeries) -> dict[str, tuple[date, ...]]:
    return _cutoff_symbol_dates(decisions, lambda dec: set(dec.weights) - set(unadjusted))


def selected_without_open(decisions: Sequence[CutoffDecision], strategy: Simulation) -> dict[str, tuple[date, ...]]:
    fills = {fill.cutoff_at: fill for fill in strategy.fills}
    return _cutoff_symbol_dates(
        decisions,
        lambda dec: (set(dec.weights) & set(fills[dec.cutoff_at].unfilled_symbols)) if dec.cutoff_at in fills else (),
    )


def price_snapshot_sha256(unadjusted: DailySeries, split_adjusted: DailySeries) -> str:
    return canonical_sha256(
        sorted(
            [adjust, symbol, day.isoformat(), str(open_), str(close)]
            for adjust, series in ((UNADJUSTED, unadjusted), (SPLIT_ADJUSTED, split_adjusted))
            for symbol, bars in series.items()
            for day, (open_, close) in bars.items()
        )
    )


def require_current_share_basis(
    vintages: Mapping[datetime, Sequence[MarketValueVintage]], tickers: Mapping[str, str], splits: Sequence[SplitEvent]
) -> None:
    events: dict[str, list[SplitEvent]] = {}
    for event in splits:
        events.setdefault(event.symbol, []).append(event)
    stale: list[str] = []
    for cutoff, rows in sorted(vintages.items()):
        for row in rows:
            if (symbol := tickers.get(row.issuer_id)) is None:
                continue
            shares_known = row.shares_knowable_at.astimezone(UTC).date()
            close_known = row.close_knowable_at.astimezone(UTC).date()
            sym_events = events.get(symbol, ())
            if split_factor_between(sym_events, after=shares_known, through=close_known) == 1:
                continue
            between = [
                f"{ev.numerator}/{ev.denominator} split on {ev.ex_date.isoformat()}"
                for ev in sym_events
                if split_factor_between([ev], after=shares_known, through=close_known) != 1
            ]
            stale.append(
                f"{symbol} at {cutoff.isoformat()} (share count known {shares_known.isoformat()}, "
                f"close known {close_known.isoformat()}, {', '.join(between)})"
            )
    if stale:
        raise ShareBasisError(
            "A share count predates a split that its close follows, so the market value mixes two share "
            f"bases ({len(stale)} found): {'; '.join(stale)}. Run strategy_history_projection_pipeline, then run the backtest again."
        )


@dataclass(frozen=True)
class BacktestOutcome:
    run_id: str
    inserted: bool
    strategy_key: str
    cutoffs: int
    trades: int
    strategy: Performance
    benchmark: Performance

    @property
    def summary(self) -> str:
        state = "succeeded" if self.inserted else "unchanged"
        return (
            f"{state}: {self.run_id[:25]} {self.strategy_key} cutoffs={self.cutoffs} trades={self.trades} "
            f"cagr={_text(self.strategy.cagr)} benchmark_cagr={_text(self.benchmark.cagr)} max_dd={_text(self.strategy.max_drawdown)}"
        )


def _text(value: Decimal | None) -> str:
    return "none" if value is None else f"{value:.4f}"


def _prior_trial_count(connection: psycopg.Connection[Any], strategy_key: str) -> int:
    row = safe_fetchone(
        connection,
        "select count(distinct run_id) from mart.backtest_runs where strategy_key = %s",
        (strategy_key,),
    )
    prior = int(row[0]) if row and row[0] is not None else 0
    return max(1, prior + 1)


def run_core_strategy_backtest(
    connection: psycopg.Connection[Any],
    *,
    tick: datetime,
    definition: StrategyDefinition | None = None,
    release_manifest_id: str | None = None,
    exploratory: bool = False,
    start_cutoff: datetime | None = None,
    end_cutoff: datetime | None = None,
) -> BacktestOutcome:
    if tick.tzinfo is None or tick.utcoffset() is None:
        raise ValueError("tick must carry a time zone")
    code_identity = deployed_code_identity(settings.environment, settings.git_commit_sha)
    definition = definition or load_strategy_definition()
    rules = execution_rules(definition)
    start_utc = start_cutoff.astimezone(UTC) if start_cutoff else None
    end_utc = end_cutoff.astimezone(UTC) if end_cutoff else None
    cutoffs = [
        c
        for c in schedule_cutoffs(connection, definition.schedule)
        if (start_utc is None or c >= start_utc) and (end_utc is None or c <= end_utc)
    ]
    if not cutoffs:
        raise BacktestPending("no quarter-end strategy inputs; run strategy_history_projection_pipeline")

    gateway = StrategyBacktestGateway(connection)
    vintages_by_cutoff = {cutoff: gateway.market_value_vintages_at(cutoff) for cutoff in cutoffs}
    rows_by_cutoff = {cutoff: gateway.rows_at(cutoff) for cutoff in cutoffs}
    allowed_universe_ids: set[str] | None = None
    if isinstance(definition, DeclarativePanelStrategyDefinition) and definition.universe != "all":
        try:
            u_issuers = universe_issuers(connection, definition.universe, cutoff=tick)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"failed to resolve scoped universe {definition.universe!r}: {exc}") from exc
        allowed_universe_ids = {item.issuer_id for item in u_issuers}
        if not allowed_universe_ids:
            raise BacktestPending(
                f"scoped universe {definition.universe!r} resolved to 0 issuers at {tick.isoformat()}"
            )
    issuer_ids = sorted(
        {
            row[0]
            for rows in rows_by_cutoff.values()
            for row in rows
            if allowed_universe_ids is None or row[0] in allowed_universe_ids
        }
    )
    canonical = canonical_history_issuers(connection, issuer_ids, known_at=tick)
    if not canonical.issuers:
        raise RuntimeError(f"no stored lineage resolves any of the {len(issuer_ids)} issuers with quarter-end inputs")
    issuers = {issuer.issuer_id: issuer for issuer in canonical.issuers}
    tickers = {issuer.issuer_id: issuer.ticker for issuer in canonical.issuers}
    if len(set(tickers.values())) != len(tickers):
        raise RuntimeError(f"two issuers resolve to one ticker: {sorted(tickers.values())}")
    canonical_rows = {
        c: [
            r
            for r in rows
            if r[0] in canonical.canonical_ids and (allowed_universe_ids is None or r[0] in allowed_universe_ids)
        ]
        for c, rows in rows_by_cutoff.items()
    }
    cutoffs = require_contiguous_quarters([c for c, rows in canonical_rows.items() if rows], definition.schedule)
    if not cutoffs:
        raise BacktestPending(
            "no quarter-end inputs under canonical issuer ids; run strategy_history_projection_pipeline"
        )
    inputs_by_cutoff = {cutoff: issuer_inputs_from_rows(canonical_rows[cutoff], cutoff_at=cutoff) for cutoff in cutoffs}
    rates: dict[datetime, RiskFreeRate] = {cutoff: risk_free_rate_at(connection, cutoff) for cutoff in cutoffs}

    decisions = decide(
        cutoffs, inputs_by_cutoff.__getitem__, issuers, definition, rate_at=lambda cutoff: rates[cutoff].value
    )
    if not any(decision.weights for decision in decisions):
        outcomes = Counter[str]()
        for decision in decisions:
            outcomes.update(decision.outcomes)
        raise RuntimeError(f"no cutoff of {len(cutoffs)} selected an issuer; outcomes {dict(sorted(outcomes.items()))}")

    symbols = sorted(tickers.values())
    unadjusted = load_daily_series(connection, symbols, adjust=UNADJUSTED)
    if not unadjusted:
        raise BacktestPending(f"no unadjusted daily bars for {len(symbols)} symbols")
    if unpriced := selected_without_bars(decisions, unadjusted):
        raise RuntimeError(
            "no daily bars for selected symbols: "
            + "; ".join(f"{sym} ({', '.join(day.isoformat() for day in days)})" for sym, days in unpriced.items())
        )
    split_adjusted = load_daily_series(connection, symbols, adjust=SPLIT_ADJUSTED)
    if missing_adjusted := sorted(set(unadjusted) - set(split_adjusted)):
        raise RuntimeError(f"no split-adjusted daily bars, so no split events, for {missing_adjusted}")
    dividends_by_sym = load_daily_dividends(connection, symbols)
    book = price_book(unadjusted, split_adjusted, dividends=dividends_by_sym)
    require_current_share_basis({c: vintages_by_cutoff[c] for c in cutoffs}, tickers, book.splits)

    strategy = simulate(
        book, [TargetPortfolio(d.cutoff_at, d.weights) for d in decisions], rules, capital=NOTIONAL_CAPITAL
    )
    if not strategy.valuations:
        raise BacktestPending(f"no session after the first cutoff {cutoffs[0].isoformat()} in the daily bars")
    if not strategy.trades:
        raise RuntimeError("the strategy selected issuers but no order filled: no open on any fill session")
    first_universe = sorted(
        tickers[item.issuer_id] for item in inputs_by_cutoff[cutoffs[0]] if item.issuer_id in tickers
    )
    if not first_universe:
        raise RuntimeError(f"no resolved issuer holds inputs at the first cutoff {cutoffs[0].isoformat()}")
    benchmark = simulate(
        book,
        [equal_weight_target(first_universe, cutoffs[0], definition.sizing.quantization)],
        benchmark_rules(rules),
        capital=NOTIONAL_CAPITAL,
    )

    avg_rf = (sum((rates[c].value for c in cutoffs), Decimal(0)) / Decimal(len(cutoffs))).quantize(Decimal("0.000001"))
    rf_param = NamedRateParameter(
        name="sharpe_risk_free_rate",
        series_id=rates[cutoffs[0]].series_id,
        value=avg_rf,
        basis=f"PIT mean 3-month Treasury yield across {len(cutoffs)} cutoff(s)",
    )
    has_dividends = bool(book.dividends)
    effective_claim_ceiling = CLAIM_CEILING_TOTAL_RETURN if has_dividends else CLAIM_CEILING

    binding: dict[str, Any] = {
        "engine_id": ENGINE_ID,
        "code_git_commit_sha": code_identity,
        "strategy_key": definition.strategy_id,
        "definition_content_sha256": definition.content_sha256,
        "cutoffs": [cutoff.isoformat() for cutoff in cutoffs],
        "input_snapshot_id": combine_snapshot_ids([snapshot_id_from_rows(canonical_rows[c]) for c in cutoffs]),
        "benchmark_universe": first_universe,
        "issuers": sorted([i.issuer_id, i.ticker, i.operating_branch.value] for i in canonical.issuers),
        "price_snapshot_sha256": price_snapshot_sha256(unadjusted, split_adjusted),
        "risk_free_rates": [
            {
                "cutoff_at": c.isoformat(),
                "series_id": rate.series_id,
                "observation_date": rate.observation_date.isoformat(),
                "annualized_rate": str(rate.value),
                "source": rate.source,
            }
            for c in cutoffs
            for rate in (rates[c],)
        ],
        "capital": str(NOTIONAL_CAPITAL),
        "benchmark_rule": BENCHMARK_RULE,
    }
    if book.dividends:
        binding["dividend_snapshot_sha256"] = canonical_sha256(
            [[d.symbol, d.ex_date.isoformat(), str(d.amount_per_share), d.currency] for d in book.dividends]
        )
    run_id = f"backtest-run:{canonical_sha256(binding)}"
    never_filled = benchmark_never_filled(benchmark)
    benchmark_by_session = {item.session: item for item in benchmark.valuations}
    valuations = _valuation_rows(
        month_end_valuations(strategy.valuations), benchmark_by_session, "1M"
    ) + _valuation_rows(strategy.valuations, benchmark_by_session, "1D")
    trades = tuple(
        (t.session, t.symbol, t.side, t.shares, t.price, t.notional, t.weight_before, t.weight_after, t.fee)
        for t in strategy.trades
    )
    strategy_perf = performance(strategy.valuations, risk_free_annual=avg_rf)
    benchmark_perf = performance(benchmark.valuations, risk_free_annual=avg_rf)
    strategy_map, benchmark_map = _decimal_map(strategy_perf), _decimal_map(benchmark_perf)
    turnover_monthly = monthly_turnover(strategy)
    trial_count = _prior_trial_count(connection, definition.strategy_id)
    stat_validation = evaluate_backtest_statistics(
        strategy.valuations,
        risk_free_annual=avg_rf,
        trial_count=trial_count,
    ).to_payload()
    fills = {fill.cutoff_at: fill for fill in strategy.fills}
    result_sha256 = canonical_sha256(
        {
            "valuations": [list(map(str, row)) for row in valuations],
            "trades": [list(map(str, row)) for row in trades],
            "strategy": strategy_map,
            "benchmark": benchmark_map,
            "turnover_monthly": str(turnover_monthly),
        }
    )
    payload: dict[str, Any] = {
        "binding": binding,
        "result_sha256": result_sha256,
        "engine_id": ENGINE_ID,
        "price_basis": PRICE_BASIS,
        "claim_ceiling": effective_claim_ceiling,
        "release_manifest_id": release_manifest_id,
        "exploratory": exploratory,
        "execution": {
            "rule_id": definition.execution.rule_id,
            "lag_sessions": definition.execution.lag_sessions,
            "price_field": definition.execution.price_field,
            "unfilled_order_behavior": definition.execution.unfilled_order_behavior,
            "transaction_cost_basis_points_per_side": str(definition.transaction_cost.basis_points),
        },
        "strategy": strategy_map,
        "benchmark": {
            "rule": BENCHMARK_RULE,
            "universe": list(first_universe),
            "unfilled_order_behavior": "next_session_open",
            "deferred_fills": [
                {
                    "symbol": item.symbol,
                    "ordered_session": item.ordered_session.isoformat(),
                    "filled_session": item.filled_session.isoformat(),
                }
                for item in benchmark.deferred_fills
            ],
            "never_filled": list(never_filled),
            "splits_applied": _splits_applied(benchmark),
            **benchmark_map,
        },
        "turnover_monthly": str(turnover_monthly),
        "sharpe_risk_free": rf_param.payload(),
        "statistical_validation": stat_validation,
        "total_dividends_received": str(strategy.total_dividends_received),
        "dividends_applied": [
            {
                "symbol": item.symbol,
                "ex_date": item.ex_date.isoformat(),
                "amount_per_share": str(item.amount_per_share),
                "shares_held": str(item.shares_held),
                "cash_credited": str(item.cash_credited),
            }
            for item in strategy.dividends_applied
        ],
        "cutoffs": [
            {
                "cutoff_at": d.cutoff_at.isoformat(),
                "fill_session": None if fill is None or fill.session is None else fill.session.isoformat(),
                "weights": {symbol: str(weight) for symbol, weight in sorted(d.weights.items())},
                "selected_issuers": list(d.selected),
                "eligible": d.eligible,
                "outcomes": dict(sorted(d.outcomes.items())),
                "unfilled_symbols": [] if fill is None else list(fill.unfilled_symbols),
                "turnover": None if fill is None else str(fill.turnover),
            }
            for d in decisions
            for fill in (fills.get(d.cutoff_at),)
        ],
        "split_events": [
            {"symbol": ev.symbol, "ex_date": ev.ex_date.isoformat(), "factor": str(ev.factor)} for ev in book.splits
        ],
        "splits_applied": _splits_applied(strategy),
        "unresolved_issuers": list(canonical.unresolved),
        "ignored_legacy_issuer_ids": sorted(canonical.merged),
        "limitations": list(
            run_limitations(never_filled, selected_without_open(decisions, strategy), has_dividends=has_dividends)
        ),
    }
    book_symbols = sorted(book.bars)
    record = BacktestRecord(
        run_id,
        definition.strategy_id,
        definition.definition_version,
        f"strategy-backtest-inputs:{len(book_symbols)}-symbols:{canonical_sha256(book_symbols)[:16]}",
        strategy.valuations[0].session,
        strategy.valuations[-1].session,
        tick,
        definition.content_sha256,
        strategy_perf,
        benchmark_perf,
        turnover_monthly,
        payload,
        tuple(valuations),
        trades,
        result_sha256,
        claim_ceiling=effective_claim_ceiling,
    )
    inserted = persist_backtest_run(connection, record)
    return BacktestOutcome(
        run_id, inserted, definition.strategy_id, len(cutoffs), len(strategy.trades), strategy_perf, benchmark_perf
    )


@dataclass(frozen=True)
class BacktestRecord:
    run_id: str
    strategy_key: str
    strategy_version: str
    universe_id: str
    start_date: date
    end_date: date
    executed_at: datetime
    definition_content_sha256: str
    strategy_performance: Performance
    benchmark_performance: Performance
    turnover_monthly: Decimal
    metrics_payload: dict[str, Any]
    valuations: tuple[tuple[str, date, Decimal, Decimal, Decimal, Decimal, Decimal], ...]
    trades: tuple[tuple[date, str, str, Decimal, Decimal, Decimal, Decimal, Decimal, Decimal], ...]
    result_sha256: str
    claim_ceiling: str = CLAIM_CEILING


def benchmark_never_filled(benchmark: Simulation) -> tuple[str, ...]:
    if not benchmark.fills:
        return ()
    late = {item.symbol for item in benchmark.deferred_fills}
    return tuple(sorted(set(benchmark.fills[0].unfilled_symbols) - late))


def run_limitations(
    never_filled: Sequence[str],
    unfilled_selections: Mapping[str, Sequence[date]],
    *,
    has_dividends: bool = False,
) -> tuple[str, ...]:
    lines = list(LIMITATIONS)
    if has_dividends:
        lines[0] = "Total return includes explicit split-unadjusted cash dividends credited on ex-date."
    if never_filled:
        lines.append(
            "These benchmark symbols had no open after the first fill, so their weight stayed cash for the whole run: "
            + ", ".join(never_filled)
            + "."
        )
    for symbol, days in sorted(unfilled_selections.items()):
        lines.append(
            f"The strategy selected {symbol} at {', '.join(day.isoformat() for day in days)}, but no open existed "
            "on the fill session, so the weight it could not buy stayed cash."
        )
    return tuple(lines)


def _splits_applied(simulation: Simulation) -> list[dict[str, str]]:
    return [
        {
            "symbol": item.symbol,
            "ex_date": item.ex_date.isoformat(),
            "factor": f"{item.numerator}/{item.denominator}",
            "shares_before": str(item.shares_before),
            "shares_after": str(item.shares_after),
        }
        for item in simulation.splits_applied
    ]


def _decimal_map(value: Performance) -> dict[str, str | None]:
    return {k: None if v is None else str(v) for k, v in value.__dict__.items()}


def _valuation_rows(
    strategy: Sequence[Valuation], benchmark: Mapping[date, Valuation], resolution: str
) -> list[tuple[str, date, Decimal, Decimal, Decimal, Decimal, Decimal]]:
    rows = []
    for item in strategy:
        if (p := benchmark.get(item.session)) is None:
            raise ValueError(f"the benchmark has no valuation on {item.session.isoformat()}")
        rows.append(
            (resolution, item.session, item.cum_nav, item.drawdown, item.gross_exposure, item.cash_weight, p.cum_nav)
        )
    return rows


_INSERT_RUN_SQL = (
    "insert into mart.backtest_runs (run_id, strategy_key, strategy_version, universe_id, start_date, end_date, status, "
    "cagr_monthly, sharpe_daily, max_dd_daily, vol_daily, turnover_monthly, calmar_daily, metrics_payload, error_message, "
    "executed_at, definition_content_sha256, price_basis, claim_ceiling, benchmark_rule, benchmark_cagr, benchmark_max_dd) "
    "values (%s, %s, %s, %s, %s, %s, 'succeeded', %s, %s, %s, %s, %s, %s, %s, null, %s, %s, %s, %s, %s, %s, %s)"
)
_INSERT_VALUATIONS_SQL = (
    "insert into mart.backtest_valuations (run_id, resolution, valuation_date, cum_nav, drawdown, gross_exposure, cash_weight, benchmark_cum_nav) "
    "values (%s, %s, %s, %s, %s, %s, %s, %s)"
)
_INSERT_TRADES_SQL = (
    "insert into mart.backtest_trades (run_id, trade_date, symbol, side, shares, execution_price, trade_value, weight_before, weight_after, fee_paid) "
    "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)


def persist_backtest_run(connection: psycopg.Connection[Any], record: BacktestRecord) -> bool:
    existing = connection.execute(
        "select metrics_payload ->> 'result_sha256' from mart.backtest_runs where run_id = %s", (record.run_id,)
    ).fetchone()
    if existing is not None:
        if existing[0] != record.result_sha256:
            raise RuntimeError(
                f"{record.run_id} exists with result {existing[0]}, this run computed {record.result_sha256}: "
                "the same code, definition and data gave a different result, so the run is not deterministic"
            )
        return False
    strategy, benchmark = record.strategy_performance, record.benchmark_performance
    connection.execute(
        _INSERT_RUN_SQL,
        (
            record.run_id,
            record.strategy_key,
            record.strategy_version,
            record.universe_id,
            record.start_date,
            record.end_date,
            strategy.cagr,
            strategy.sharpe,
            strategy.max_drawdown,
            strategy.volatility,
            record.turnover_monthly,
            strategy.calmar,
            json.dumps(record.metrics_payload, sort_keys=True),
            record.executed_at,
            record.definition_content_sha256,
            PRICE_BASIS,
            record.claim_ceiling,
            BENCHMARK_RULE,
            benchmark.cagr,
            benchmark.max_drawdown,
        ),
    )
    with connection.cursor() as cursor:
        for sql, rows in ((_INSERT_VALUATIONS_SQL, record.valuations), (_INSERT_TRADES_SQL, record.trades)):
            cursor.executemany(sql, [(record.run_id, *row) for row in rows])
    return True


__all__ = [
    "LIMITATIONS",
    "NOTIONAL_CAPITAL",
    "BacktestOutcome",
    "BacktestPending",
    "BacktestRecord",
    "CutoffDecision",
    "benchmark_never_filled",
    "decide",
    "deployed_code_identity",
    "persist_backtest_run",
    "price_book",
    "price_snapshot_sha256",
    "run_core_strategy_backtest",
    "run_limitations",
    "schedule_cutoffs",
    "selected_without_bars",
    "selected_without_open",
]
