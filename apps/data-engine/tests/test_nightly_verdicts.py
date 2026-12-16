"""Nightly verdicts (#876 W1) and the model-provider key probe (#876 W2).

Every check asserted here through the deployed job (`execute_in_process` on the job the lane
registers), with the collaborators faked and the verdict writer captured: a red check must
write `ok = false` AND leave the Dagster run red; a green one writes `ok = true`; a check whose
name no lane declares writes nothing. The probe is driven through the real source gateway with
`httpx.Client.post` faked, so the ledger row it leaves is the one production leaves.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import dagster as dg
import httpx
import psycopg
import pytest
from data_engine.config import settings
from data_engine.lanes import quality, standards
from data_engine.quality import model_key_health, nightly_verdicts
from data_engine.sources import gateway, llm
from truealpha_runtime.testing import skip_or_fail

pytestmark = pytest.mark.deps

TICK = "2026-09-16T00:15:00+00:00"
FAKE_KEY = "sk-test-not-a-real-key-0123456789"


@pytest.fixture
def written(monkeypatch) -> list[dict[str, Any]]:
    """Every verdict the checks record, instead of a database row."""
    rows: list[dict[str, Any]] = []

    def record(name: str, **kwargs: Any) -> None:
        rows.append({"check": name, **kwargs})

    monkeypatch.setattr(nightly_verdicts, "record", record)
    return rows


# --- the recorder ----------------------------------------------------------------------


class _Sink:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.rows: list[tuple] = []
        self.kwargs: dict[str, Any] = {}

    def __call__(self, *_args: Any, **kwargs: Any) -> _Sink:
        self.kwargs = kwargs
        return self

    def __enter__(self) -> _Sink:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def execute(self, sql: str, params: tuple = ()) -> _Sink:
        if self.fail:
            raise psycopg.OperationalError("connection to server failed")
        # #756: a database declares its own environment, and `declared_environment` refuses a
        # database that has not. A sink that answered nothing here would fail every check that
        # resolves a head, for the wrong reason.
        self._declares_environment = sql.strip() == "select environment from mart.environment_identity"
        # The surface proof needs one scheduled head to prove anything (#28 V3); this database
        # serves one fresh TOPT head.
        self._reads_served_heads = "from mart.served_head" in sql
        if "insert into ops.nightly_verdicts" in sql:
            self.rows.append(params)
        return self

    def fetchall(self) -> list:
        if getattr(self, "_reads_served_heads", False):
            return [("universe:topt-us-2026-03-31", "fresh", "available", None)]
        return []

    def fetchone(self) -> Any:
        return ("staging",) if getattr(self, "_declares_environment", False) else None


def test_a_green_check_records_ok_on_its_own_autocommit_connection(monkeypatch) -> None:
    sink = _Sink()
    monkeypatch.setattr(psycopg, "connect", sink)
    tick = datetime(2026, 9, 16, 0, 15, tzinfo=UTC)
    with nightly_verdicts.verdict(
        "output_invariants", registered={"output_invariants"}, run_id="r" * 36, tick=tick
    ) as o:
        o.summary = "19 held, 0 deferred, 0 empty"
    assert sink.kwargs == {
        "connect_timeout": settings.database_connect_timeout_seconds,
        "options": "-c lock_timeout=30000 -c statement_timeout=600000",
        "autocommit": True,
    }, "the verdict must survive the check's own transaction, on a connection that times out"
    assert sink.rows == [("output_invariants", tick, True, "19 held, 0 deferred, 0 empty", "r" * 36)]


def test_a_failing_check_records_red_and_still_raises(monkeypatch) -> None:
    sink = _Sink()
    monkeypatch.setattr(psycopg, "connect", sink)
    with (
        pytest.raises(dg.Failure, match="suite failed"),
        nightly_verdicts.verdict(
            "output_invariants", registered={"output_invariants"}, run_id="abcdef12-x", tick=None
        ) as o,
    ):
        o.summary = "exit 1: 1 failed (peg_bounded)"
        raise dg.Failure("suite failed")
    ((name, ran_at, ok, summary, run_id),) = sink.rows
    assert (name, ok, summary, run_id) == (
        "output_invariants",
        False,
        "failed: exit 1: 1 failed (peg_bounded)",
        "abcdef12-x",
    )
    # No tick: a manual run is dated when it completed, which is a measurement, not a default.
    assert abs((datetime.now(UTC) - ran_at).total_seconds()) < 60


def test_a_check_that_reports_a_gap_records_red_and_lets_the_op_go_on(monkeypatch) -> None:
    """#1851, staging 2026-11-23: theme purity counted 10 rows without a model answer and recorded its
    verdict green, because only an exception made a verdict red."""
    sink = _Sink()
    monkeypatch.setattr(psycopg, "connect", sink)
    with nightly_verdicts.verdict(
        "theme_purity@topt", registered={"theme_purity@topt"}, run_id="r" * 36, tick=None
    ) as o:
        o.summary = "18/20 theme-purity rows published; 2 got no model answer"
        o.failed = True
    ((name, _ran_at, ok, summary, _run_id),) = sink.rows
    assert (name, ok, summary) == (
        "theme_purity@topt",
        False,
        "failed: 18/20 theme-purity rows published; 2 got no model answer",
    )


def test_a_crash_is_summarized_by_its_type_never_its_text(monkeypatch) -> None:
    """A connection error's text names its server; the summary is published on /health."""
    sink = _Sink()
    monkeypatch.setattr(psycopg, "connect", sink)
    with (
        pytest.raises(psycopg.OperationalError),
        nightly_verdicts.verdict("theme_purity@topt", registered={"theme_purity@topt"}, run_id="0123abcd-9", tick=None),
    ):
        raise psycopg.OperationalError('connection to server at "192.0.2.10", port 5432 failed')
    ((_, _, ok, summary, _),) = sink.rows
    assert ok is False
    assert summary == "failed: OperationalError — see Dagster run 0123abcd"
    assert "192.0.2.10" not in summary


def test_a_red_verdict_that_cannot_be_written_does_not_hide_the_checks_own_failure(monkeypatch) -> None:
    monkeypatch.setattr(psycopg, "connect", _Sink(fail=True))
    with (
        pytest.raises(dg.Failure, match="the real failure"),
        nightly_verdicts.verdict("output_invariants", registered={"output_invariants"}, run_id="r", tick=None),
    ):
        raise dg.Failure("the real failure")


def test_a_green_verdict_that_cannot_be_written_turns_the_run_red(monkeypatch) -> None:
    """Otherwise the watchdog reads yesterday's row and the loss is invisible."""
    monkeypatch.setattr(psycopg, "connect", _Sink(fail=True))
    with (
        pytest.raises(psycopg.OperationalError),
        nightly_verdicts.verdict("output_invariants", registered={"output_invariants"}, run_id="r", tick=None),
    ):
        pass


def test_an_undeclared_name_records_nothing(written) -> None:
    """A manual run over a universe no schedule ticks is not a nightly check."""
    with nightly_verdicts.verdict(
        "theme_purity@universe:adhoc", registered=standards.NIGHTLY_VERDICTS, run_id="r", tick=None
    ):
        pass
    assert written == []


def test_a_malformed_tick_tag_dates_the_verdict_by_completion_instead_of_failing() -> None:
    """Raising here would fail the run before `verdict()` is entered, leaving no row at all."""
    context = dg.build_op_context(run_tags={nightly_verdicts.TICK_TAG: "yesterday-ish"})
    assert nightly_verdicts.tick_of(context) is None
    context = dg.build_op_context(run_tags={nightly_verdicts.TICK_TAG: "2026-09-16T00:15:00"})
    assert nightly_verdicts.tick_of(context) == datetime(2026, 9, 16, 0, 15, tzinfo=UTC)
    assert nightly_verdicts.tick_of(dg.build_op_context()) is None


def test_a_summary_is_one_bounded_line() -> None:
    assert nightly_verdicts.bounded("a\nb   c") == "a b c"
    assert len(nightly_verdicts.bounded("x" * 1000)) == nightly_verdicts.SUMMARY_LIMIT
    assert nightly_verdicts.bounded("  ") == "no summary"


def test_an_invalid_name_is_refused_before_the_database_is() -> None:
    with pytest.raises(ValueError, match="not a verdict name"):
        nightly_verdicts.record("Theme Purity", ran_at=datetime.now(UTC), ok=True, summary="x", run_id="r")


# --- the quality lane, through its deployed jobs ---------------------------------------


def _suite(monkeypatch, *, exit_code: int, printed: str) -> None:
    def main(_argv: list[str]) -> int:
        print(printed)
        return exit_code

    monkeypatch.setattr(quality.output_invariants, "main", main)


def _surfaces(monkeypatch, *, mismatched: bool) -> None:
    from data_engine.quality import surface_proof

    run = "capture-run:" + "a" * 64
    verdicts = (
        surface_proof.SurfaceVerdict("rankings", "strategy-run-repository.ts", run, run),
        surface_proof.SurfaceVerdict(
            "themes", "theme-purity.ts", run, "capture-run:" + "b" * 64 if mismatched else run
        ),
    )
    monkeypatch.setattr(surface_proof, "prove", lambda *_a, **_k: verdicts)
    # Every universe settled: the wait and the snapshot's own check find nothing in flight.
    monkeypatch.setattr(quality, "settling", lambda *_a, **_k: {})
    monkeypatch.setattr(psycopg, "connect", _Sink())


def test_the_nightly_job_records_both_verdicts_green_at_its_tick(monkeypatch, written) -> None:
    seen_argv: list[list[str]] = []

    def main(argv: list[str]) -> int:
        seen_argv.append(list(argv))
        print("  ok       selected-weights-close: 20 row(s) examined\n  FACT     node-sign-policy: 1 violation(s)")
        return 0

    monkeypatch.setattr(quality.output_invariants, "main", main)
    _surfaces(monkeypatch, mismatched=False)
    result = quality.output_invariants_job.execute_in_process(tags={nightly_verdicts.TICK_TAG: TICK})
    assert result.success
    assert seen_argv and "--require-coverage" in seen_argv[0]
    assert "--persist" in seen_argv[0] and "--dagster-run-id" in seen_argv[0]
    by_name = {row["check"]: row for row in written}
    assert set(by_name) == {"output_invariants", "report_surface_proof", "llm_semantic_audit"}
    assert all(row["ok"] for row in written)
    assert all(row["ran_at"] == datetime.fromisoformat(TICK) for row in written), "ran_at is the tick"
    assert by_name["output_invariants"]["summary"] == "1 held, 1 fact, 0 empty"
    assert by_name["report_surface_proof"]["summary"] == "2/2 surfaces serve the governed head"


def test_a_violated_invariant_is_a_red_verdict_without_failing_the_dagster_run(monkeypatch, written) -> None:
    _suite(
        monkeypatch,
        exit_code=1,
        printed="  ok       gppe: 20 row(s) examined\ninvariant failed: peg_bounded: 2 violation(s) — PEG is bounded. Offending rows: NVDA 999",
    )
    _surfaces(monkeypatch, mismatched=True)
    result = quality.output_invariants_job.execute_in_process(tags={nightly_verdicts.TICK_TAG: TICK})
    assert result.success, "data-quality red facts must not crash Dagster jobs"
    by_name = {row["check"]: row for row in written}
    assert by_name["output_invariants"]["ok"] is False
    assert by_name["output_invariants"]["summary"] == "failed: exit 1: 1 failed (peg_bounded); 1 held, 0 empty"
    assert "NVDA" not in by_name["output_invariants"]["summary"], "offending rows stay in the run log"
    assert by_name["report_surface_proof"]["ok"] is False
    assert (
        by_name["report_surface_proof"]["summary"] == "failed: 1/2 surfaces serve the governed head; mismatched: themes"
    )


def test_output_invariants_requires_coverage_on_empty_population(monkeypatch, written) -> None:
    """#1949: scheduled output_invariants passes --require-coverage so 0-row critical invariants record red."""
    from data_engine.quality import output_invariants

    empty_critical = output_invariants.Invariant(
        id="empty-critical",
        kind="critical",
        claim="must examine real rows",
        violations="select 1 where false",
        population="select 0",
    )

    class _EmptyCur:
        def __init__(self) -> None:
            self._sql = ""

        def execute(self, sql: str, _params: Any = None) -> None:
            self._sql = sql

        def fetchall(self) -> list[tuple]:
            if "select 0" in self._sql:
                return [(0,)]
            return []

        def __enter__(self) -> _EmptyCur:
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

    class _EmptyConn:
        def cursor(self) -> _EmptyCur:
            return _EmptyCur()

        def commit(self) -> None:
            return None

        def __enter__(self) -> _EmptyConn:
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

    orig_check = output_invariants.check
    monkeypatch.setattr(
        output_invariants,
        "check",
        lambda db_url, **kw: orig_check(
            db_url,
            **{**kw, "invariants": (empty_critical,), "connect": lambda *_a, **_k: _EmptyConn()},
        ),
    )
    _surfaces(monkeypatch, mismatched=False)
    result = quality.output_invariants_job.execute_in_process(tags={nightly_verdicts.TICK_TAG: TICK})
    assert result.success
    by_name = {row["check"]: row for row in written}
    assert by_name["output_invariants"]["ok"] is False
    assert "empty-critical" in by_name["output_invariants"]["summary"]
    assert "1 empty" in by_name["output_invariants"]["summary"]


def test_the_nightly_schedule_stamps_its_tick_on_the_run() -> None:
    tick = datetime(2026, 9, 16, 0, 15, tzinfo=UTC)
    request = quality.output_invariants_schedule(dg.build_schedule_context(scheduled_execution_time=tick))
    assert request.run_key == tick.isoformat()
    assert request.tags[nightly_verdicts.TICK_TAG] == tick.isoformat()


def test_output_invariants_waits_for_in_flight_ticks_before_running_suite(monkeypatch, written) -> None:
    tick = {"universe-list:qqq": "qqq_live_pipeline run 1a2b3c4d is started"}
    answers = [tick, tick, {}]
    slept: list[float] = []
    suite_called_when_settled: list[bool] = []

    def settling(_connection, _instance, *, now):
        return dict(answers.pop(0) if len(answers) > 1 else answers[0])

    def main(_argv: list[str]) -> int:
        suite_called_when_settled.append(answers == [{}])
        print("  ok       peg_bounded: 20 row(s) examined")
        return 0

    monkeypatch.setattr(quality, "settling", settling)
    monkeypatch.setattr(quality, "_sleep", slept.append)
    monkeypatch.setattr(psycopg, "connect", _Sink())
    monkeypatch.setattr(quality.output_invariants, "main", main)
    quality.run_output_invariants(dg.build_op_context(run_tags={nightly_verdicts.TICK_TAG: TICK}))
    assert slept == [quality.SURFACE_SETTLE_POLL_SECONDS] * 2
    assert suite_called_when_settled == [True]
    assert [(row["check"], row["ok"]) for row in written] == [("output_invariants", True), ("llm_semantic_audit", True)]


@pytest.mark.parametrize(
    ("environment", "universes"),
    [
        ("production", ("topt", "universe-list:qqq")),
        ("prod", ("topt", "universe-list:qqq")),
        ("staging", ("topt", "universe-list:qqq", "universe-list:sp500")),
    ],
)
def test_the_confidence_report_records_a_verdict_for_each_universe_the_environment_runs(
    monkeypatch, written, environment: str, universes: tuple[str, ...]
) -> None:
    """The contract lists the universes of each environment: production skips S&P 500 while staging runs all three."""
    from data_engine.datahub import confidence_report

    monkeypatch.setattr(settings, "environment", environment)
    monkeypatch.setattr(psycopg, "connect", _Sink())
    monkeypatch.setattr(confidence_report, "compile_report", lambda *_a, **_k: None)
    for universe in ("topt", "universe-list:qqq", "universe-list:sp500"):
        config = quality.ConfidenceReportConfig(executed_at="2026-09-16T00:45:00+00:00", universe=universe)
        quality.run_confidence_report(dg.build_op_context(), config)
    assert [(row["check"], row["ok"], row["summary"]) for row in written] == [
        (f"datahub_confidence_report@{universe}", None, "no governed head") for universe in universes
    ]
    assert all(row["ran_at"] == datetime.fromisoformat("2026-09-16T00:45:00+00:00") for row in written)


@pytest.mark.parametrize(
    ("check", "universe"),
    [
        (standards.THEME_PURITY_VERDICT, "universe-list:sp500"),
        (standards.QUESTION_COVERAGE_VERDICT, "universe-list:sp500"),
        (quality.CONFIDENCE_REPORT_VERDICT, "universe-list:sp500"),
    ],
)
def test_production_records_no_sp500_verdict_and_staging_does(written, monkeypatch, check: str, universe: str) -> None:
    """Per-universe verdicts are registered from the contract: production skips stopped sp500; staging records it."""
    name = nightly_verdicts.check_name(check, universe)
    declared = {*standards.NIGHTLY_VERDICTS, *quality.NIGHTLY_VERDICTS}
    assert name in declared, "every environment declares the name; the contract decides where it is recorded"

    for environment, recorded in (("production", False), ("prod", False), ("staging", True)):
        monkeypatch.setattr(settings, "environment", environment)
        written.clear()
        with nightly_verdicts.verdict(name, registered=declared, run_id="r", tick=None):
            pass
        assert bool(written) is recorded, environment


def test_a_crashing_confidence_report_is_a_red_verdict(monkeypatch, written) -> None:
    from data_engine.datahub import confidence_report

    def crash(*_a: Any, **_k: Any) -> None:
        raise KeyError("families")

    monkeypatch.setattr(psycopg, "connect", _Sink())
    monkeypatch.setattr(confidence_report, "compile_report", crash)
    config = quality.ConfidenceReportConfig(executed_at="2026-09-16T00:45:00+00:00", universe="topt")
    with pytest.raises(KeyError):
        quality.run_confidence_report(dg.build_op_context(), config)
    assert [(row["check"], row["ok"]) for row in written] == [("datahub_confidence_report@topt", False)]


def test_confidence_report_verdict_is_pending_without_comparator_and_red_when_zero_compared(
    monkeypatch, written
) -> None:
    """#1523 S3: Comparator registered, 0 compared: red. No comparator: pending. Never red for a rate."""
    from data_engine.datahub import confidence_report

    base_report = {
        "universe_id": "universe:topt-us-2026-06-30",
        "cutoff": "2026-06-30T00:00:00+00:00",
        "run_id": "capture-run:" + "9" * 64,
        "sources_connected": [],
        "families": {},
        "accuracy": {"close": {"agreement_rate": "1"}},
    }

    class _CommitSink(_Sink):
        def commit(self) -> None:
            return None

    monkeypatch.setattr(psycopg, "connect", _CommitSink())
    monkeypatch.setattr(quality, "_await_settled", lambda *_a, **_k: None)
    monkeypatch.setattr(quality, "stale_served_heads", lambda *_a, **_k: [])
    monkeypatch.setattr(confidence_report, "persist", lambda *_a, **_k: "datahub-confidence-report:" + "1" * 64)
    monkeypatch.setattr(quality, "record_oracle_outcomes_safely", lambda *_a, **_k: 0)
    config = quality.ConfidenceReportConfig(executed_at="2026-09-16T00:45:00+00:00", universe="topt")

    # 1. No comparator -> pending (ok=None)
    monkeypatch.setattr(confidence_report, "compile_report", lambda *_a, **_k: {**base_report, "comparators": {}})
    quality.run_confidence_report(dg.build_op_context(), config)
    assert [(row["check"], row["ok"], row["summary"]) for row in written] == [
        ("datahub_confidence_report@topt", None, "no comparator for universe:topt-us-2026-06-30")
    ]

    # 2. Comparator registered, 0 compared -> red (ok=False) recorded without raising dg.Failure
    written.clear()
    monkeypatch.setattr(
        confidence_report,
        "compile_report",
        lambda *_a, **_k: {**base_report, "comparators": {"filing": {"compared": 0, "disagree": 0}}},
    )
    quality.run_confidence_report(dg.build_op_context(), config)
    assert [(row["check"], row["ok"]) for row in written] == [("datahub_confidence_report@topt", False)]

    # 3. Comparator registered, >0 compared with 0 disagrees (even on small sample) -> green
    written.clear()
    monkeypatch.setattr(
        confidence_report,
        "compile_report",
        lambda *_a, **_k: {
            **base_report,
            "comparators": {"filing": {"compared": 18, "disagree": 0, "wilson_95_upper_bound": "0.176"}},
        },
    )
    quality.run_confidence_report(dg.build_op_context(), config)
    assert [(row["check"], row["ok"]) for row in written] == [("datahub_confidence_report@topt", True)]

    # 4. Comparator with disagree > 0 breaching Wilson 95% ceiling -> red (#2010)
    written.clear()
    monkeypatch.setattr(
        confidence_report,
        "compile_report",
        lambda *_a, **_k: {
            **base_report,
            "comparators": {"filing": {"compared": 5, "disagree": 5, "wilson_95_upper_bound": "1.0"}},
        },
    )
    quality.run_confidence_report(dg.build_op_context(), config)
    assert [(row["check"], row["ok"]) for row in written] == [("datahub_confidence_report@topt", False)]
    assert "Wilson 95% ceiling breached" in str(written[0]["summary"])

    # 5. Oracle magnitude disagreement outside [0.67, 1.5] -> red (#2010)
    written.clear()
    monkeypatch.setattr(quality, "count_magnitude_disagreements", lambda *_a, **_k: 2)
    monkeypatch.setattr(
        confidence_report,
        "compile_report",
        lambda *_a, **_k: {
            **base_report,
            "comparators": {"independent_parse": {"compared": 1500, "disagree": 0, "wilson_95_upper_bound": "0.002"}},
        },
    )
    quality.run_confidence_report(dg.build_op_context(), config)
    assert [(row["check"], row["ok"]) for row in written] == [("datahub_confidence_report@topt", False)]
    assert "2 Oracle magnitude breach(es)" in str(written[0]["summary"])


def test_oracle_gate_helpers_bound_magnitude_and_wilson_ceiling() -> None:
    from decimal import Decimal

    from data_engine.datahub import oracle_outcomes

    seen: list[tuple[str, object]] = []

    class _MagConn:
        def execute(self, sql: str, params: object = None):
            seen.append((sql, params))
            return self

        def fetchone(self) -> tuple[int]:
            return (4,)

    assert oracle_outcomes.count_magnitude_disagreements(_MagConn(), run_id="capture-run:1") == 4  # type: ignore[arg-type]
    assert seen[0][1] == ("capture-run:1", "disagree", "sign_differs", Decimal("1.5"), Decimal("0.67"))
    assert oracle_outcomes.count_magnitude_disagreements(object(), run_id="r") == 0  # type: ignore[arg-type]

    breached = oracle_outcomes.wilson_breached_comparators(
        {
            "clean_small": {"compared": 18, "disagree": 0, "wilson_95_upper_bound": "0.176"},
            "clean_large": {"compared": 500, "disagree": 1, "wilson_95_upper_bound": "0.011"},
            "bad": {"compared": 10, "disagree": 2, "wilson_95_upper_bound": "0.510"},
            "bad_computed": {"compared": 10, "disagree": 2},
        }
    )
    assert len(breached) == 2
    assert any(b.startswith("bad(2/10") for b in breached)
    assert any(b.startswith("bad_computed(2/10") for b in breached)


def test_market_data_freshness_is_red_when_one_symbol_is_stale() -> None:
    """#1523 S3: market_data_freshness reads the oldest symbol's newest trading date (one stale symbol -> red)."""
    from data_engine.lanes import market_data

    class _BarCursor:
        def __init__(self, rows: list[tuple[str, Any]]) -> None:
            self._rows = rows

        def __enter__(self) -> _BarCursor:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def execute(self, _query: str, _params: Any = None) -> None:
            return None

        def fetchall(self) -> list[tuple[str, Any]]:
            return list(self._rows)

    class _BarConn:
        def __init__(self, rows: list[tuple[str, Any]]) -> None:
            self._rows = rows

        def cursor(self) -> _BarCursor:
            return _BarCursor(self._rows)

    now = datetime(2026, 10, 6, 12, 0, tzinfo=UTC)  # latest closed session is 2026-10-05
    conn = _BarConn(
        [("AAPL", datetime(2026, 10, 5, tzinfo=UTC).date()), ("MSFT", datetime(2026, 9, 25, tzinfo=UTC).date())]
    )
    verdict_result = market_data.judge_bar_freshness(conn, ["AAPL", "MSFT"], now=now)  # type: ignore[arg-type]
    assert verdict_result.ok is False
    assert "2026-09-25" in verdict_result.summary


# --- the surface proof judges a settled head (2026-09-17) --------------------------------


class _Snapshot(_Sink):
    """The proof's connection: records how it was configured before anything was read."""

    def __init__(self) -> None:
        super().__init__()
        self.isolation_level = None
        self.read_only = None


def _proof_run(monkeypatch, written, *, pending: list[dict[str, str]], verdicts=None) -> tuple[list, list]:
    """Drive the proof op with `settling` answering from `pending` in turn (the last answer
    repeats); returns what `prove` was handed and every sleep the wait asked for."""
    from data_engine.quality import surface_proof

    run = "capture-run:" + "a" * 64
    answers = list(pending)
    proved: list = []
    slept: list = []

    def settling(connection, instance, *, now):
        assert isinstance(instance, dg.DagsterInstance), "the wait reads the run list of the proof's own instance"
        return dict(answers.pop(0) if len(answers) > 1 else answers[0])

    def prove(connection, *, executed_at, settling):
        proved.append({"connection": connection, "settling": dict(settling)})
        return verdicts or (
            surface_proof.SurfaceVerdict("rankings", "strategy-run-repository.ts", run, run, universe="topt"),
            surface_proof.SurfaceVerdict("themes", "theme-purity.ts", run, run, universe="topt"),
        )

    monkeypatch.setattr(quality, "settling", settling)
    monkeypatch.setattr(surface_proof, "prove", prove)
    monkeypatch.setattr(quality, "_sleep", slept.append)
    snapshot = _Snapshot()
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: snapshot)
    quality.run_report_surface_proof(dg.build_op_context(run_tags={nightly_verdicts.TICK_TAG: TICK}))
    return proved, slept


def test_the_proof_waits_while_a_tick_is_running_then_judges_the_settled_head(monkeypatch, written) -> None:
    """00:15 on 2026-09-17: the QQQ tick was still running. The proof now waits for it instead
    of racing its commit, and judges inside one repeatable-read snapshot."""
    tick = {"universe-list:qqq": "qqq_live_pipeline run 1a2b3c4d is started"}
    proved, slept = _proof_run(monkeypatch, written, pending=[tick, tick, {}])
    assert slept == [quality.SURFACE_SETTLE_POLL_SECONDS] * 2
    ((call),) = proved
    assert call["settling"] == {}, "judged once nothing was in flight"
    assert call["connection"].isolation_level == psycopg.IsolationLevel.REPEATABLE_READ
    assert call["connection"].read_only is True
    assert [(row["check"], row["ok"], row["summary"]) for row in written] == [
        ("report_surface_proof", True, "2/2 surfaces serve the governed head")
    ]


def test_a_universe_still_settling_when_the_wait_runs_out_is_named_in_progress_not_failed(monkeypatch, written) -> None:
    from datetime import timedelta

    from data_engine.quality import surface_proof

    monkeypatch.setattr(quality, "SURFACE_SETTLE_TIMEOUT", timedelta(0))
    run = "capture-run:" + "a" * 64
    why = "qqq_live_pipeline run 1a2b3c4d is started"
    verdicts = (
        surface_proof.SurfaceVerdict("rankings", "strategy-run-repository.ts", run, run, universe="topt"),
        surface_proof.SurfaceVerdict(
            "coverage [qqq]",
            "datahub-stats.ts",
            run,
            "capture-run:" + "b" * 64,
            universe="universe-list:qqq",
            in_progress=why,
        ),
    )
    proved, slept = _proof_run(monkeypatch, written, pending=[{"universe-list:qqq": why}], verdicts=verdicts)
    assert slept == [], "the wait is bounded"
    assert proved[0]["settling"] == {"universe-list:qqq": why}, "the snapshot is told what has not settled"
    assert [(row["check"], row["ok"], row["summary"]) for row in written] == [
        ("report_surface_proof", True, "1/2 surfaces serve the governed head; in progress: coverage [qqq]")
    ]


def test_a_mismatch_beside_an_in_progress_surface_records_red_fact(monkeypatch, written) -> None:
    from datetime import timedelta

    from data_engine.quality import surface_proof

    monkeypatch.setattr(quality, "SURFACE_SETTLE_TIMEOUT", timedelta(0))
    run = "capture-run:" + "a" * 64
    verdicts = (
        surface_proof.SurfaceVerdict("themes", "theme-purity.ts", run, None, universe="topt"),
        surface_proof.SurfaceVerdict(
            "coverage [qqq]", "datahub-stats.ts", run, None, universe="universe-list:qqq", in_progress="settling"
        ),
    )
    _proof_run(monkeypatch, written, pending=[{"universe-list:qqq": "settling"}], verdicts=verdicts)
    ((row),) = written
    assert row["ok"] is False
    assert row["summary"] == (
        "failed: 0/2 surfaces serve the governed head; in progress: coverage [qqq]; mismatched: themes"
    )


def _add_run(instance: dg.DagsterInstance, job_name: str, status: dg.DagsterRunStatus, run_config=None) -> str:
    import uuid

    run_id = str(uuid.uuid4())
    instance.add_run(dg.DagsterRun(job_name=job_name, run_id=run_id, status=status, run_config=run_config or {}))
    return run_id


def test_the_runs_that_hold_a_universe_are_its_ticks_and_its_report_writers() -> None:
    from data_engine.lanes.capture import CANARY_JOB_NAME, QQQ_LIVE_JOB_NAME, TOPT_LIVE_JOB_NAME

    instance = dg.DagsterInstance.ephemeral()
    assert quality.runs_in_flight(instance) == {}

    qqq_tick = _add_run(instance, QQQ_LIVE_JOB_NAME, dg.DagsterRunStatus.STARTED)
    _add_run(instance, TOPT_LIVE_JOB_NAME, dg.DagsterRunStatus.SUCCESS)
    _add_run(instance, CANARY_JOB_NAME, dg.DagsterRunStatus.STARTED)  # no report surface follows the canary
    assert quality.runs_in_flight(instance) == {
        "universe-list:qqq": f"{QQQ_LIVE_JOB_NAME} run {qqq_tick[:8]} is started"
    }

    # A head-reports run a sensor has created but not yet submitted is committed to running;
    # its universe comes from its config, so one an operator launched without tags is waited on
    # too. (QUEUED counts the same way; a queued run cannot be built here without a code origin.)
    reports = _add_run(
        instance,
        standards.HEAD_REPORTS_JOB_NAME,
        dg.DagsterRunStatus.NOT_STARTED,
        {"ops": {"run_theme_purity": {"config": {"universe": "topt", "executed_at": TICK}}}},
    )
    assert quality.runs_in_flight(instance)["topt"] == (
        f"{standards.HEAD_REPORTS_JOB_NAME} run {reports[:8]} is not started"
    )
    assert dg.DagsterRunStatus.QUEUED in quality.UNFINISHED_RUN_STATUSES

    # An unfinished run from half a day ago is a dead worker, not a reason to wait.
    assert quality.runs_in_flight(instance, now=datetime.now(UTC) + quality.IN_FLIGHT_MAX_AGE) == {}

    # Standard backfill does not block surface settling (#2130); head-reports uses its configured universe.
    instance = dg.DagsterInstance.ephemeral()
    _add_run(
        instance,
        standards.STANDARD_BACKFILL_JOB_NAME,
        dg.DagsterRunStatus.STARTING,
        {"ops": {"run_standard_backfill": {"config": {"executed_at": TICK}}}},
    )
    assert quality.runs_in_flight(instance) == {}
    assert quality.SURFACE_SETTLE_TIMEOUT.total_seconds() == 900.0


def test_topt_baseline_awaits_topt_settling_and_records_pending_while_reports_settle(
    monkeypatch: pytest.MonkeyPatch, written
) -> None:
    from contextlib import nullcontext

    from data_engine.quality import surface_proof, topt_baseline

    awaited: list[str | None] = []
    monkeypatch.setattr(quality, "_await_settled", lambda _ctx, *, universe=None: awaited.append(universe))
    monkeypatch.setattr(quality.db, "connect", lambda **_kw: nullcontext(object()))
    monkeypatch.setattr(
        surface_proof,
        "fresh_heads_without_reports",
        lambda *_a, **_k: {"topt": "head capture-run:abc recorded 3 min ago; its reports are not written yet"},
    )
    monkeypatch.setattr(
        topt_baseline,
        "read_q1",
        lambda _conn: topt_baseline.Row("Q1", "fail", "Q1 GPPE 16/16: no coverage report names this head"),
    )
    monkeypatch.setattr(topt_baseline, "read_quota", lambda *_a, **_k: topt_baseline.Row("R1", "pass", "ok"))
    monkeypatch.setattr(topt_baseline, "read_server", lambda **_k: topt_baseline.Row("C1", "pass", "ok"))
    monkeypatch.setattr(topt_baseline, "read_schema", lambda *_a, **_k: topt_baseline.Row("S", "pass", "ok"))

    res = json.loads(quality.run_topt_baseline(dg.build_op_context(run_tags={nightly_verdicts.TICK_TAG: TICK})))
    assert awaited == ["topt"]
    assert res["pending"] is True
    assert [(row["check"], row["ok"]) for row in written] == [("topt_baseline", None)]


def test_runs_in_flight_filters_orphaned_runs_and_isolates_by_universe(monkeypatch) -> None:
    """Orphaned STARTED runs (> ORPHAN_RUN_MAX_AGE or failed worker health) are ignored, and universe scopes waits (#2059)."""
    from datetime import timedelta

    from dagster._core.launcher import CheckRunHealthResult, WorkerStatus
    from data_engine.lanes.capture import QQQ_LIVE_JOB_NAME, SP500_LIVE_JOB_NAME, TOPT_LIVE_JOB_NAME

    instance = dg.DagsterInstance.ephemeral()
    monkeypatch.setattr(settings, "environment", "staging")
    qqq_run_id = _add_run(instance, QQQ_LIVE_JOB_NAME, dg.DagsterRunStatus.STARTED)
    sp500_run_id = _add_run(instance, SP500_LIVE_JOB_NAME, dg.DagsterRunStatus.STARTED)
    topt_run_id = _add_run(instance, TOPT_LIVE_JOB_NAME, dg.DagsterRunStatus.STARTED)

    # Universe isolation: topt ignores qqq and sp500, and exclude_run_id skips self.
    assert list(quality.runs_in_flight(instance, universe="topt")) == ["topt"]
    assert quality.runs_in_flight(instance, universe="topt", exclude_run_id=topt_run_id) == {}
    assert list(quality.runs_in_flight(instance, universe="qqq")) == ["universe-list:qqq"]
    assert list(quality.runs_in_flight(instance, universe="universe-list:sp500")) == ["universe-list:sp500"]

    # Age-based orphan detection (> ORPHAN_RUN_MAX_AGE) ignores STARTED runs while keeping NOT_STARTED up to IN_FLIGHT_MAX_AGE.
    pending_topt = _add_run(
        instance,
        standards.HEAD_REPORTS_JOB_NAME,
        dg.DagsterRunStatus.NOT_STARTED,
        {"ops": {"x": {"config": {"universe": "topt"}}}},
    )
    aged = quality.runs_in_flight(instance, now=datetime.now(UTC) + quality.ORPHAN_RUN_MAX_AGE + timedelta(minutes=1))
    assert aged == {"topt": f"{standards.HEAD_REPORTS_JOB_NAME} run {pending_topt[:8]} is not started"}

    # Worker health orphan detection ignores runs whose worker reports WorkerStatus.FAILED.
    class _DeadQqqLauncher:
        supports_check_run_worker_health = True

        def check_run_worker_health(self, run: dg.DagsterRun) -> CheckRunHealthResult:
            status = WorkerStatus.FAILED if run.run_id == qqq_run_id else WorkerStatus.RUNNING
            return CheckRunHealthResult(status, "probe")

    monkeypatch.setattr(instance, "_run_launcher", _DeadQqqLauncher())
    assert list(quality.runs_in_flight(instance, universe="qqq")) == []
    assert list(quality.runs_in_flight(instance, universe="universe-list:sp500")) == ["universe-list:sp500"]
    assert sp500_run_id != qqq_run_id


def test_await_settled_deduplicates_within_output_invariants_job(monkeypatch) -> None:
    """Within one output_invariants_check run, _await_settled runs once across its two sequential ops (#2059)."""
    from contextlib import nullcontext
    from types import SimpleNamespace

    calls: list[str | None] = []
    monkeypatch.setattr(quality.db, "connect", lambda: nullcontext(object()))

    def fake_settling(_conn, _inst, *, now, universe=None, exclude_run_id=None):
        calls.append(exclude_run_id)
        return {}

    monkeypatch.setattr(quality, "settling", fake_settling)
    quality._SETTLED_OUTPUT_INVARIANTS_RUNS.clear()
    try:
        log = SimpleNamespace(info=lambda *_a: None, warning=lambda *_a: None)
        ctx1 = SimpleNamespace(
            job_name=quality.OUTPUT_INVARIANTS_JOB_NAME, run_id="run-1111", instance=object(), log=log
        )
        ctx2 = SimpleNamespace(
            job_name=quality.OUTPUT_INVARIANTS_JOB_NAME, run_id="run-2222", instance=object(), log=log
        )
        quality._await_settled(ctx1)  # type: ignore[arg-type]
        quality._await_settled(ctx1)  # type: ignore[arg-type]
        quality._await_settled(ctx2)  # type: ignore[arg-type]
        assert calls == ["run-1111", "run-2222"]
    finally:
        quality._SETTLED_OUTPUT_INVARIANTS_RUNS.clear()


# --- the standards lane's daily head reports -------------------------------------------


def test_head_reports_record_purity_and_coverage_per_universe(monkeypatch, written) -> None:
    from data_engine.datahub import question_coverage
    from data_engine.datahub.capture_core import theme_purity

    class _NoHead(_Sink):
        def execute(self, *_a: Any, **_k: Any) -> _NoHead:
            return self

        def fetchone(self) -> None:
            return None

        def commit(self) -> None:
            return None

    monkeypatch.setattr(psycopg, "connect", _NoHead())
    monkeypatch.setattr(question_coverage, "governed_head", lambda *_a, **_k: None)
    monkeypatch.setattr(question_coverage, "compile_report", lambda *_a, **_k: None)
    monkeypatch.setattr(theme_purity, "materialize_theme_purity", lambda *_a, **_k: ())
    tick = datetime(2026, 9, 16, 23, 30, tzinfo=UTC)

    monkeypatch.setattr(settings, "environment", "staging")
    written.clear()
    for request in standards.head_reports_schedule.evaluate_tick(
        dg.build_schedule_context(scheduled_execution_time=tick)
    ).run_requests:
        result = standards.head_reports_pipeline_job.execute_in_process(run_config=request.run_config)
        assert result.success
    assert sorted(row["check"] for row in written) == sorted(standards.NIGHTLY_VERDICTS)
    assert all(row["ok"] is None and row["ran_at"] == tick for row in written)

    monkeypatch.setattr(settings, "environment", "production")
    written.clear()
    for request in standards.head_reports_schedule.evaluate_tick(
        dg.build_schedule_context(scheduled_execution_time=tick)
    ).run_requests:
        result = standards.head_reports_pipeline_job.execute_in_process(run_config=request.run_config)
        assert result.success
    assert sorted(row["check"] for row in written) == sorted(
        check for check in standards.NIGHTLY_VERDICTS if not check.endswith("@universe-list:sp500")
    )


def test_the_purity_summary_counts_rows_and_carries_no_value(monkeypatch, written) -> None:
    """The line is public: counts of (issuer, theme) rows, never a purity value."""
    from decimal import Decimal
    from types import SimpleNamespace

    from data_engine.datahub import question_coverage
    from data_engine.datahub.capture_core import theme_purity

    run = "capture-run:" + "c" * 64
    head = question_coverage.GovernedHead("universe:topt-us-2026-03-31", run, datetime(2026, 9, 16, 22, 45, tzinfo=UTC))
    rows = tuple(
        SimpleNamespace(entity_id=f"issuer:cik:{cik}", theme=theme, result=SimpleNamespace(value=value, flags=[]))
        for cik, theme, value in (
            (1, "ai", Decimal("0.8123")),
            (1, "cloud", None),
            (2, "ai", Decimal("0.4567")),
        )
    )

    class _Conn(_Sink):
        def commit(self) -> None:
            return None

    monkeypatch.setattr(psycopg, "connect", _Conn())
    monkeypatch.setattr(question_coverage, "governed_head", lambda *_a, **_k: head)
    monkeypatch.setattr(standards, "universe_issuers", lambda *_a, **_k: [])
    monkeypatch.setattr(theme_purity, "materialize_theme_purity", lambda *_a, **_k: rows)
    config = standards.StandardBackfillConfig(executed_at="2026-09-16T23:30:00+00:00", universe="topt")
    standards.run_theme_purity(dg.build_op_context(), config, "{}")
    ((row),) = written
    assert (row["check"], row["ok"]) == ("theme_purity@topt", True)
    assert row["summary"] == f"2/3 theme-purity rows published on {run[:24]}"
    assert "0.8123" not in row["summary"] and "0.4567" not in row["summary"]


def test_a_failing_purity_op_is_a_red_verdict_and_a_red_run(monkeypatch, written) -> None:
    from data_engine.datahub import question_coverage
    from data_engine.datahub.capture_core import theme_purity

    def crash(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("filing-extraction-model: HTTP 401")

    class _Conn(_Sink):
        def commit(self) -> None:
            return None

        def rollback(self) -> None:
            return None

    cutoff = datetime(2026, 9, 16, 22, 45, tzinfo=UTC)
    head = question_coverage.GovernedHead("universe:topt-us-2026-03-31", "capture-run:" + "c" * 64, cutoff)
    monkeypatch.setattr(psycopg, "connect", _Conn())
    monkeypatch.setattr(question_coverage, "governed_head", lambda *_a, **_k: head)
    monkeypatch.setattr(standards, "_universe_tickers", lambda *_a, **_k: {})
    monkeypatch.setattr(theme_purity, "materialize_theme_purity", crash)

    persisted_reports: list[str] = []
    monkeypatch.setattr(
        question_coverage,
        "compile_report",
        lambda *_a, **_k: {
            "universe": "topt",
            "universe_id": head.universe_id,
            "run_id": head.run_id,
            "cutoff": cutoff.isoformat(),
            "denominator": 1,
            "questions": {
                "q1": {
                    "answered": 1,
                    "denominator": 1,
                    "actionable_denominator": 1,
                    "actionable_coverage_pct": 100.0,
                    "pipeline_gap": 0,
                    "unavailable": {},
                    "missing": 0,
                }
            },
        },
    )
    monkeypatch.setattr(
        question_coverage,
        "persist",
        lambda *_a, **_k: persisted_reports.append(head.run_id) or "question-coverage-report:1",
    )
    request = standards.head_reports_request(
        "topt",
        "2026-09-16T23:30:00+00:00",
        run_key="head:test",
        only_if_stale=False,
    )
    result = standards.head_reports_pipeline_job.execute_in_process(run_config=request.run_config, raise_on_error=False)
    assert not result.success
    universe = "topt"
    assert persisted_reports == [head.run_id], "run_question_coverage must still persist despite upstream failure"
    assert (f"theme_purity@{universe}", False) in [(row["check"], row["ok"]) for row in written]
    assert written[0]["summary"].startswith("failed: RuntimeError — see Dagster run ")


def test_calibrated_confidence_accepts_whitespace_in_theme_case_id() -> None:
    """Real theme names like 'AI infrastructure' must not fail ContinuousConfidenceInput."""
    from decimal import Decimal

    from data_engine.datahub._helpers import calibrated_confidence_for

    score = calibrated_confidence_for(
        "segment-revenue-confidence:v1",
        "model:glm-5.3-flash",
        case_id="theme:AI infrastructure:company:cik:59478:000005947826000013",
        evidence_id="accession:000005947826000013",
    )
    assert Decimal("0") < score <= Decimal("1")
    # Coverage never ran, so it wrote nothing: its verdict goes stale and the tool names it.


# --- the model-provider key probe (W2) --------------------------------------------------


def _provider(monkeypatch, answer: Any) -> list[Any]:
    """Fake the network under the real gateway: `answer` is an int (an HTTP error status),
    an exception to raise, or a body to return with 200."""
    asked: list[Any] = []

    def _transport(url: str, headers: dict[str, str], body: bytes) -> tuple[int, bytes]:
        asked.append(SimpleNamespace(url=url, data=body, headers=headers, get_header=lambda k: headers.get(k)))
        if isinstance(answer, int):
            return answer, b'{"error": {"message": "token expired"}}'
        if isinstance(answer, BaseException):
            raise answer
        return 200, answer

    monkeypatch.setattr(settings, "llm_api_key", FAKE_KEY)
    monkeypatch.setattr(model_key_health, "_test_transport", _transport, raising=False)
    orig_probe = model_key_health.probe
    monkeypatch.setattr(
        model_key_health,
        "probe",
        lambda *, transport=None: orig_probe(transport=transport or _transport),
    )
    return asked


_OK_BODY = json.dumps(
    {
        "model": "glm-served",
        "choices": [{"message": {"content": '{"ok": true}'}}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
    }
).encode()


@pytest.mark.parametrize(
    ("answer", "outcome", "status"),
    [
        (401, "auth-rejected", 401),
        (403, "auth-rejected", 403),
        (503, "provider-error", 503),
        (httpx.ConnectError("[Errno 8] nodename nor servname provided: provider.example"), "unreachable", None),
        (httpx.ReadTimeout("timed out"), "unreachable", None),
        (b"<html>not json</html>", "provider-error", None),
        (_OK_BODY, "answered", None),
    ],
)
def test_the_probe_classifies_every_outcome_and_leaks_nothing(
    monkeypatch, call_ledger, answer, outcome, status
) -> None:
    _provider(monkeypatch, answer)
    with gateway.run_scope("dagster:probe-run"):
        health = model_key_health.probe()
    assert (health.outcome, health.status_code) == (outcome, status)
    assert health.ok is (outcome == "answered")
    for secret in (FAKE_KEY, FAKE_KEY[-10:], "provider.example", "token expired"):
        assert secret not in health.summary, "the verdict is public: no key, no host, no vendor text"
    assert (f"HTTP {status}" in health.summary) if status is not None else ("HTTP " not in health.summary)
    # One ledger row, under the watchdog's caller, attributed to the run that asked (#729).
    ((row),) = call_ledger
    assert (row.source, row.caller, row.run_key) == (llm.SOURCE, model_key_health.CALLER, "dagster:probe-run")
    assert row.ok is (outcome == "answered")


def test_no_seated_key_is_a_red_verdict_without_a_call(monkeypatch, call_ledger) -> None:
    asked = _provider(monkeypatch, _OK_BODY)
    monkeypatch.setattr(settings, "llm_api_key", "")
    health = model_key_health.probe()
    assert (health.ok, health.outcome) == (False, "not-configured")
    assert asked == [] and list(call_ledger) == []


def test_the_probe_is_one_minimal_ask_that_persists_nothing(monkeypatch, call_ledger) -> None:
    asked = _provider(monkeypatch, _OK_BODY)
    persisted: list[Any] = []
    monkeypatch.setattr(llm, "_replay", lambda *a, **k: persisted.append(a) or None)
    model_key_health.probe()
    (request,) = asked
    body = json.loads(request.data or b"{}")
    assert body["max_tokens"] == model_key_health.PROBE_TASK.max_tokens <= 16
    assert body["messages"][1]["content"] == "ping"
    assert request.get_header("Authorization") == f"Bearer {FAKE_KEY}"
    assert persisted == [], "persist=False: no replay lookup, no invocation row"


def test_a_revoked_key_is_a_red_run_and_a_red_verdict_through_the_deployed_job(
    monkeypatch, written, call_ledger
) -> None:
    """#832 + ADR A8: the provider answers 401, the verdict is red (ok=False), without crashing Dagster op."""
    _provider(monkeypatch, 401)
    tick = "2026-09-16T06:00:00+00:00"
    result = quality.model_key_health_job.execute_in_process(
        tags={nightly_verdicts.TICK_TAG: tick}, raise_on_error=False
    )
    assert result.success
    ((row),) = written
    assert (row["check"], row["ok"], row["ran_at"]) == ("model_key_health", False, datetime.fromisoformat(tick))
    assert "auth-rejected" in row["summary"] and "HTTP 401" in row["summary"]
    assert FAKE_KEY not in row["summary"]
    ((ledger_row),) = call_ledger
    assert ledger_row.caller == model_key_health.CALLER
    assert ledger_row.run_key == f"dagster:{result.run_id}"


def test_a_working_key_is_a_green_verdict_through_the_deployed_job(monkeypatch, written) -> None:
    _provider(monkeypatch, _OK_BODY)
    result = quality.model_key_health_job.execute_in_process(tags={nightly_verdicts.TICK_TAG: TICK})
    assert result.success
    assert [(row["check"], row["ok"]) for row in written] == [("model_key_health", True)]


def test_transient_429_and_1302_capacity_errors_record_pending_verdict(monkeypatch, written, call_ledger) -> None:
    """Transient 429 / 1302 / ModelCapacityRefused record ok=None (pending), while 401/403 stay red."""
    assert model_key_health.classify(llm.ModelHTTPError(429, "limit", "1302")).ok is None
    assert model_key_health.classify(llm.ModelHTTPError(400, "busy", "1302")).ok is None
    assert model_key_health.classify(llm.ModelCapacityRefused("slot busy", transient=True)).ok is None
    assert model_key_health.classify(llm.ModelCapacityRefused("misconfigured", transient=False)).ok is False

    monkeypatch.setattr(
        model_key_health,
        "probe",
        lambda: model_key_health.classify(llm.ModelHTTPError(429, "rate limit", "1302")),
    )
    result = quality.model_key_health_job.execute_in_process(tags={nightly_verdicts.TICK_TAG: TICK})
    assert result.success
    assert len(written) == 1
    assert written[0]["check"] == "model_key_health"
    assert written[0]["ok"] is None
    assert "capacity-limited" in written[0]["summary"]
    assert "provider code 1302" in written[0]["summary"]


def test_the_probe_is_scheduled_daily_before_the_watchdog_reads_it() -> None:
    """The scheduled audit reads the verdicts at 07:00 UTC."""
    report_hour = 7
    schedule = quality.defs.get_schedule_def("model_key_health_schedule")
    minute, hour, *rest = schedule.cron_schedule.split()
    assert rest == ["*", "*", "*"] and int(hour) < report_hour
    assert schedule.default_status == dg.DefaultScheduleStatus.RUNNING
    tick = datetime(2026, 9, 16, int(hour), int(minute), tzinfo=UTC)
    request = schedule(dg.build_schedule_context(scheduled_execution_time=tick))
    assert request.tags[nightly_verdicts.TICK_TAG] == tick.isoformat()


def test_every_declared_verdict_name_fits_the_column() -> None:
    from importlib import import_module

    from data_engine.lanes import LANE_MODULES

    declared = frozenset().union(*(getattr(import_module(m), "NIGHTLY_VERDICTS", ()) for m in LANE_MODULES))
    assert all(nightly_verdicts.is_valid_name(name) for name in declared)


def test_output_invariants_on_advance_sensor_heals_a_red_verdict_once_per_head_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When output_invariants is red and a governed head advances, the sensor launches
    one run per heads state regardless of image digest changes."""

    class _HeadCursor:
        def __enter__(self) -> _HeadCursor:
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

        def execute(self, _sql: str) -> _HeadCursor:
            return self

        def fetchall(self) -> list[tuple[str, str]]:
            return [("universe:topt-us-2026-03-31", "capture-run:abc")]

    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _HeadCursor())
    monkeypatch.setattr(settings, "image_digest", "sha256:1234567890abcdef")
    monkeypatch.setattr(quality, "newest_is_red", lambda name: name == "output_invariants")

    ctx = dg.build_sensor_context()
    items = list(quality.output_invariants_on_advance_sensor(ctx))
    assert len(items) == 1 and isinstance(items[0], dg.RunRequest)
    assert items[0].run_key == "heads:universe:topt-us-2026-03-31=capture-run:abc"

    # Digest changes alone do not re-trigger the sensor on identical governed heads.
    monkeypatch.setattr(settings, "image_digest", "sha256:fedcba0987654321")
    items_second = list(quality.output_invariants_on_advance_sensor(ctx))
    assert len(items_second) == 1 and isinstance(items_second[0], dg.SkipReason)


# --- persistence (real schema; skips without a local Postgres) ---------------------------


def _connection() -> psycopg.Connection:
    try:
        connection = psycopg.connect(settings.database_url, connect_timeout=3, autocommit=False)
    except psycopg.OperationalError:
        if os.environ.get("DATABASE_URL"):
            raise
        skip_or_fail("no local Postgres")
    (table,) = connection.execute("select to_regclass('ops.nightly_verdicts')").fetchone() or (None,)
    if table is None:
        connection.close()
        skip_or_fail("ops.nightly_verdicts missing (make db-migrate)")
    return connection


def test_verdicts_append_and_are_never_rewritten() -> None:
    """The recorder's own statement against the migrated table, inside a transaction that is
    rolled back: the table is append-only, so a committed test row could never be removed."""
    connection = _connection()
    try:
        tick = datetime(2026, 9, 16, 0, 15, tzinfo=UTC)
        for ok, summary in ((False, "failed: x"), (True, "ok")):
            connection.execute(nightly_verdicts.INSERT_SQL, ("output_invariants", tick, ok, summary, "test-run"))
        rows = connection.execute(
            "select ok, summary from ops.nightly_verdicts where dagster_run_id = 'test-run' order by verdict_id"
        ).fetchall()
        assert rows == [(False, "failed: x"), (True, "ok")]
        with pytest.raises(psycopg.errors.RaiseException), connection.transaction():
            connection.execute("update ops.nightly_verdicts set ok = true where dagster_run_id = 'test-run'")
        with pytest.raises(psycopg.errors.RaiseException), connection.transaction():
            connection.execute("delete from ops.nightly_verdicts where dagster_run_id = 'test-run'")
        for bad in (("Not A Name", "x"), ("output_invariants", ""), ("output_invariants", "x" * 301)):
            with pytest.raises(psycopg.errors.CheckViolation), connection.transaction():
                connection.execute(nightly_verdicts.INSERT_SQL, (bad[0], tick, True, bad[1], "test-run"))
        # The health endpoint's read (llm_service.main.NIGHTLY_VERDICTS_SQL) orders the newest
        # row per check by (ran_at, recorded_at): the later of two same-tick rows wins.
        newest = connection.execute(
            "select distinct on (check_name) ok from ops.nightly_verdicts "
            "where dagster_run_id = 'test-run' order by check_name, ran_at desc, recorded_at desc"
        ).fetchone()
        assert newest == (True,)
    finally:
        connection.rollback()
        connection.close()
