"""Tests for truealpha_tools.nightly_verdicts — the page the nightly Dagster checks never had (#876).

A red nightly run was a row in `dagster.runs` and nothing else; a stopped daemon looked like a
quiet night; the model key sat revoked in production until a human read the ledger (#832).
The check reads `/api/health`'s `nightly_verdicts` and fails on a red, stale or missing one.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from truealpha_tools import nightly_verdicts as _module

pytestmark = pytest.mark.deps

check = _module.check_nightly_verdicts
REPO_ROOT = Path(__file__).resolve().parents[3]

URL = "https://truealpha-staging.truealpha.club/api/health"
NOW = datetime(2026, 9, 16, 7, 0, tzinfo=UTC)
EXPECTED = _module.load_expectations()


def _fresh_pointers(
    universes: tuple[str, ...] = (
        "universe:topt-us-2026-03-31",
        "universe:qqq-us-2026-03-31",
        "universe:sp500-us-2026-03-31",
    ),
) -> list[dict[str, object]]:
    return [{"universe_id": uid, "freshness": "fresh", "availability": "available"} for uid in universes]


def _health(
    verdicts: object,
    *,
    status: int = 200,
    release: str = "v0.0.70",
    governed_pointers: object = None,
) -> object:
    pointers = _fresh_pointers() if governed_pointers is None else governed_pointers

    def http_get(url: str) -> tuple[int, str]:
        return status, json.dumps(
            {
                "status": "ok",
                "git_sha": release,
                "data_engine_git_sha": release,
                "governed_pointers": pointers,
                "nightly_verdicts": verdicts,
            }
        )

    return http_get


def _main_set(_ref: str) -> str:
    """The deployed release declares exactly main's set."""
    return _module.EXPECTATIONS_PATH.read_text(encoding="utf-8")


def _main_contract(_ref: str) -> str:
    """The deployed release declares exactly main's environment contract."""
    return (REPO_ROOT / _module.RELEASE_CONTRACT_PATH).read_text(encoding="utf-8")


def _verdict(
    name: str,
    hours_ago: float,
    *,
    ok: bool | None = True,
    summary: str = "ok",
    last_ok_hours_ago: float | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "check": name,
        "ran_at": (NOW - timedelta(hours=hours_ago)).isoformat(),
        "ok": ok,
        "summary": summary,
    }
    if last_ok_hours_ago is not None:
        payload["last_ok_at"] = (NOW - timedelta(hours=last_ok_hours_ago)).isoformat()
    elif ok is True:
        payload["last_ok_at"] = payload["ran_at"]
    return payload


def _all_green(hours_ago: float = 7.0) -> list[dict[str, object]]:
    return [_verdict(name, hours_ago) for name in sorted(EXPECTED)]


def _run(verdicts: object, *, governed_pointers: object = None, **kwargs: object) -> int:
    kwargs.setdefault("reader", _main_set)
    kwargs.setdefault("contract_reader", _main_contract)
    return check(
        URL,
        environment="production",
        http_get=_health(verdicts, governed_pointers=governed_pointers),
        now=NOW,
        **kwargs,
    )


def test_every_check_green_and_on_time_passes(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(_all_green()) == 0
    assert "all " in capsys.readouterr().out


_ROLLING_SUMMARY = "canary_live_pipeline (2 of 9 runs failed). 30 jobs, 2 of 400 runs failed in 7 days"


def _with(name: str, hours_ago: float, **kwargs: object) -> list[dict[str, object]]:
    return [v for v in _all_green() if v["check"] != name] + [_verdict(name, hours_ago, **kwargs)]


def test_the_release_gate_logs_a_red_rolling_verdict_as_a_fact_and_passes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A 7-day failure rate can be red from runs before the judged release (wangzitian0/infra2#2517)."""
    verdicts = _with("job_run_health", 1.0, ok=False, summary=_ROLLING_SUMMARY)

    assert _run(verdicts) == 1
    assert "job_run_health: red since" in capsys.readouterr().err

    assert _run(verdicts, rolling_as_facts=True) == 0
    captured = capsys.readouterr()
    assert "production: fact: job_run_health: red since" in captured.out
    assert _ROLLING_SUMMARY in captured.out
    assert captured.err == ""


@pytest.mark.parametrize(
    "other",
    sorted(
        name
        for name, expectation in EXPECTED.items()
        # Production schedules no sp500 universe, so its release gate expects no sp500 verdict.
        if expectation.kind == "critical" and name != "job_run_health" and "sp500" not in name
    ),
)
def test_the_release_gate_still_fails_on_every_other_red_critical_verdict(
    capsys: pytest.CaptureFixture[str], other: str
) -> None:
    verdicts = _with(other, 1.0, ok=False, summary="red regression")
    assert _run(verdicts, rolling_as_facts=True) == 1
    assert f"{other}: red since" in capsys.readouterr().err


@pytest.mark.parametrize("ok", [True, False, None])
def test_the_release_gate_still_fails_on_a_stale_rolling_verdict(
    capsys: pytest.CaptureFixture[str], ok: bool | None
) -> None:
    stale = EXPECTED["job_run_health"].max_age_hours + 1
    assert _run(_with("job_run_health", stale, ok=ok), rolling_as_facts=True) == 1
    assert "stopped ticking" in capsys.readouterr().err


def test_the_release_gate_still_fails_on_a_missing_rolling_verdict(capsys: pytest.CaptureFixture[str]) -> None:
    verdicts = [v for v in _all_green() if v["check"] != "job_run_health"]
    assert _run(verdicts, rolling_as_facts=True) == 1
    assert "job_run_health: no verdict at all" in capsys.readouterr().err


def test_only_the_production_release_gate_row_passes_the_rolling_flag() -> None:
    """The scheduled audit reads the same verdict and keeps failing on it."""
    rows = json.loads((REPO_ROOT / "runtime-hooks.manifest.json").read_text(encoding="utf-8"))["checks"]
    assert [row["id"] for row in rows if "--rolling-as-facts" in " ".join(row["argv"])] == ["prod_verdicts"]


def test_the_command_line_flag_reaches_the_judgement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _release_repo(tmp_path)
    now = datetime.now(UTC)
    sp500 = set(_sp500_checks())
    verdicts = [
        {
            "check": name,
            "ran_at": (now - timedelta(hours=2)).isoformat(),
            "ok": name != "job_run_health",
            "summary": "ok",
        }
        for name in sorted(EXPECTED)
        if name not in sp500
    ]
    body = json.dumps(
        {
            "git_sha": "v0.0.70",
            "data_engine_git_sha": "v0.0.70",
            "governed_pointers": _fresh_pointers(("universe:topt-us-2026-03-31", "universe:qqq-us-2026-03-31")),
            "nightly_verdicts": verdicts,
        }
    )
    monkeypatch.setattr(_module, "_default_http_get", lambda url: (200, body))
    argv = [URL, "--environment", "production", "--repo", str(repo)]

    assert _module.main(argv) == 1
    assert _module.main([*argv, "--rolling-as-facts"]) == 0


@pytest.mark.parametrize(
    "critical_check",
    [
        "market_data_freshness",
        "model_key_health",
        "output_invariants",
        "job_run_health",
        "report_surface_proof",
        "research_cards",
        "nightly_backtest",
        "topt_baseline",
        "macro_freshness",
        "datahub_confidence_report@topt",
        "question_coverage@topt",
    ],
)
def test_a_red_on_time_critical_verdict_fails_and_exits_nonzero(
    capsys: pytest.CaptureFixture[str], critical_check: str
) -> None:
    """Core health/data-integrity verdicts are critical and page when red even if fresh (#2010)."""
    verdicts = [v for v in _all_green() if v["check"] != critical_check]
    verdicts.append(_verdict(critical_check, 1.0, ok=False, summary="red regression"))
    assert _run(verdicts) == 1
    assert f"{critical_check}: red since" in capsys.readouterr().err


@pytest.mark.parametrize(
    "fact_check",
    [
        "llm_semantic_audit",
        "theme_purity@topt",
    ],
)
def test_a_red_on_time_fact_verdict_logs_fact_and_passes(capsys: pytest.CaptureFixture[str], fact_check: str) -> None:
    """Observational verdicts surface as facts without blocking the audit."""
    verdicts = [v for v in _all_green() if v["check"] != fact_check]
    verdicts.append(_verdict(fact_check, 1.0, ok=False, summary="429 rate limited / coverage gap"))
    assert _run(verdicts) == 0
    out = capsys.readouterr().out
    assert f"fact: {fact_check}: red since" in out
    assert "1 fact observation(s) logged" in out


def test_a_red_but_stale_fact_verdict_fails_for_staleness(capsys: pytest.CaptureFixture[str]) -> None:
    """A stalled daemon or dead job cannot hide behind kind='fact' once past 2x cadence."""
    limit = EXPECTED["theme_purity@topt"].max_age_hours
    verdicts = [v for v in _all_green() if v["check"] != "theme_purity@topt"]
    verdicts.append(_verdict("theme_purity@topt", limit + 1, ok=False, summary="stale red"))
    assert _run(verdicts) == 1
    assert "stopped ticking" in capsys.readouterr().err


def test_invalid_verdict_kind_is_refused() -> None:
    with pytest.raises(_module.VerdictCheckFailure, match="invalid verdict kind"):
        _module.parse_expectations(json.dumps({"checks": {"bad": {"cadence_hours": 24, "job": "j", "kind": "warn"}}}))


def test_a_stale_verdict_fails_even_when_green(capsys: pytest.CaptureFixture[str]) -> None:
    """The daemon-died shape: the last verdict was green, two days and more ago."""
    limit = EXPECTED["output_invariants"].max_age_hours
    verdicts = [v for v in _all_green() if v["check"] != "output_invariants"]
    verdicts.append(_verdict("output_invariants", limit + 1))
    assert _run(verdicts) == 1
    err = capsys.readouterr().err
    assert "output_invariants" in err and "stopped ticking" in err


def test_the_bound_is_twice_the_cadence() -> None:
    for expectation in EXPECTED.values():
        assert expectation.max_age_hours == 2 * expectation.cadence_hours
    within = [v for v in _all_green() if v["check"] != "output_invariants"]
    within.append(_verdict("output_invariants", EXPECTED["output_invariants"].max_age_hours - 1))
    assert _run(within) == 0


def test_a_pending_verdict_passes_and_is_reported_in_notes(capsys: pytest.CaptureFixture[str]) -> None:
    verdicts = [v for v in _all_green() if v["check"] != "job_run_health"]
    verdicts.append(
        _verdict("job_run_health", 2.0, ok=None, summary="no scheduled or forced run yet", last_ok_hours_ago=12.0)
    )
    assert _run(verdicts) == 0
    out = capsys.readouterr().out
    assert "pending: job_run_health: pending (no scheduled or forced run yet)" in out


def test_a_pending_verdict_without_fresh_last_ok_at_fails(capsys: pytest.CaptureFixture[str]) -> None:
    limit = EXPECTED["job_run_health"].max_age_hours
    missing_last_ok = [v for v in _all_green() if v["check"] != "job_run_health"]
    missing_last_ok.append(_verdict("job_run_health", 2.0, ok=None, summary="pending"))
    assert _run(missing_last_ok) == 1
    assert "last_ok_at missing" in capsys.readouterr().err

    stale_last_ok = [v for v in _all_green() if v["check"] != "job_run_health"]
    stale_last_ok.append(_verdict("job_run_health", 2.0, ok=None, summary="pending", last_ok_hours_ago=limit + 1.0))
    assert _run(stale_last_ok) == 1
    assert "last ok verdict was" in capsys.readouterr().err


def test_a_stale_pending_verdict_fails(capsys: pytest.CaptureFixture[str]) -> None:
    limit = EXPECTED["job_run_health"].max_age_hours
    verdicts = [v for v in _all_green() if v["check"] != "job_run_health"]
    verdicts.append(_verdict("job_run_health", limit + 1, ok=None, summary="no run yet"))
    assert _run(verdicts) == 1
    err = capsys.readouterr().err
    assert "job_run_health" in err and "stopped ticking" in err


def test_a_missing_check_fails(capsys: pytest.CaptureFixture[str]) -> None:
    """A check the release declares and never recorded: nothing ever ticked it."""
    verdicts = [v for v in _all_green() if v["check"] != "theme_purity@topt"]
    assert _run(verdicts) == 1
    assert "theme_purity@topt: no verdict at all" in capsys.readouterr().err


def test_an_empty_report_fails_for_every_expected_check(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run([]) == 1
    err = capsys.readouterr().err
    expected_in_prod = {name for name in EXPECTED if not name.endswith("@universe-list:sp500")}
    assert all(name in err for name in expected_in_prod)


def test_the_newest_verdict_per_check_is_the_one_judged() -> None:
    verdicts = [v for v in _all_green() if v["check"] != "output_invariants"]
    verdicts += [_verdict("output_invariants", 30.0, ok=False), _verdict("output_invariants", 6.0)]
    assert _run(verdicts) == 0


def test_the_age_is_measured_against_the_checkers_clock() -> None:
    """The entry carries a timestamp, not an age: a service's clock cannot vouch for it."""
    verdicts = [v for v in _all_green() if v["check"] != "report_surface_proof"]
    verdicts.append(_verdict("report_surface_proof", 96.0))
    assert _run(verdicts) == 1


def test_a_future_dated_verdict_fails_instead_of_masking_the_schedule(capsys: pytest.CaptureFixture[str]) -> None:
    """The health read orders by ran_at, so a run launched with a future tick would stand in
    front of every scheduled one and never age: green forever, whatever the daemon does."""
    verdicts = [v for v in _all_green() if v["check"] != "output_invariants"]
    verdicts.append(_verdict("output_invariants", -30.0))
    assert _run(verdicts) == 1
    assert "in the future" in capsys.readouterr().err
    skewed = [v for v in _all_green() if v["check"] != "output_invariants"]
    skewed.append(_verdict("output_invariants", -_module.FUTURE_TOLERANCE_HOURS / 2))
    assert _run(skewed) == 0, "ordinary clock skew is not a failure"


def test_a_missing_or_empty_verdict_report_fails_never_passes_by_omission(capsys: pytest.CaptureFixture[str]) -> None:
    def missing_http_get(url: str) -> tuple[int, str]:
        return 200, json.dumps({"status": "ok", "git_sha": "v0.0.56", "governed_pointers": _fresh_pointers()})

    assert (
        check(
            URL,
            environment="production",
            http_get=missing_http_get,
            reader=_main_set,
            contract_reader=_main_contract,
            now=NOW,
        )
        == 1
    )
    assert "missing nightly_verdicts" in capsys.readouterr().err
    assert _run([], reader=lambda ref: None) == 1
    assert "empty nightly_verdicts" in capsys.readouterr().err


def test_a_data_engine_release_before_the_expectations_bounds_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    """When verdicts are present and pointers are fresh, a pre-expectations release does not fail."""
    assert _run(_all_green(), reader=lambda ref: None) == 0
    assert "predates" in capsys.readouterr().out


def test_a_check_added_on_main_is_not_demanded_of_a_release_that_does_not_run_it() -> None:
    """Production lags main by design (14 days): a check a later PR adds must not turn its
    leg red until a release that records it is deployed there."""
    released = json.loads(_module.EXPECTATIONS_PATH.read_text(encoding="utf-8"))
    del released["checks"]["model_key_health"]
    verdicts = [v for v in _all_green() if v["check"] != "model_key_health"]
    assert _run(verdicts, reader=lambda ref: json.dumps(released)) == 0
    assert _run(verdicts) == 1, "the same report is red against a release that declares the probe"


def test_the_expectations_are_read_at_the_data_engines_release() -> None:
    asked: list[str] = []

    def reader(ref: str) -> str:
        asked.append(ref)
        return _main_set(ref)

    def http_get(url: str) -> tuple[int, str]:
        return 200, json.dumps(
            {
                "git_sha": "v0.0.71",
                "data_engine_git_sha": "v0.0.70",
                "governed_pointers": _fresh_pointers(),
                "nightly_verdicts": _all_green(),
            }
        )

    assert check(URL, http_get=http_get, reader=reader, contract_reader=_main_contract, now=NOW) == 0
    assert asked == ["v0.0.70"]


def test_an_unresolvable_release_bounds_mains_set_rather_than_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    def unknown_ref(ref: str) -> str:
        raise _module.VerdictCheckFailure(f"{ref!r} is not a commit in this checkout")

    assert _run([], reader=unknown_ref) == 1
    assert "main's set" in capsys.readouterr().err


def test_a_verdict_the_release_no_longer_declares_is_reported_not_bounded(capsys: pytest.CaptureFixture[str]) -> None:
    verdicts = [*_all_green(), _verdict("retired_check", 400.0, ok=False)]
    assert _run(verdicts) == 0
    assert "retired_check" in capsys.readouterr().out


def test_an_unreadable_report_fails_never_passes_by_omission(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run("unknown") == 1
    assert "unknown" in capsys.readouterr().err


def test_unreachable_non_json_or_malformed_fails() -> None:
    assert check(URL, http_get=_health([], status=503), reader=_main_set, now=NOW) == 1

    def broken(url: str) -> tuple[int, str]:
        return 200, "<html>gateway</html>"

    assert check(URL, http_get=broken, reader=_main_set, now=NOW) == 1
    assert _run([{"check": "output_invariants"}]) == 1
    assert _run([{**_verdict("output_invariants", 1.0), "ok": "true"}]) == 1, "ok must be a boolean"
    assert _run({"output_invariants": True}) == 1


def test_a_naive_timestamp_is_read_as_utc() -> None:
    verdicts = [
        {**entry, "ran_at": (NOW - timedelta(hours=7)).replace(tzinfo=None).isoformat()} for entry in _all_green()
    ]
    assert _run(verdicts) == 0


def test_the_git_reader_reads_the_file_as_each_release_declared_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Isolate every git call below from the repository this test runs in. A git hook (the
    # pre-push run) exports GIT_DIR and friends, which would otherwise point `init`, `add`
    # and `commit` at the OUTER repository; the identity travels as environment variables
    # so nothing is ever written to any git config, and user/system config is not read.
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    scratch = tmp_path / "release-repo"
    scratch.mkdir()
    for name, value in {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CEILING_DIRECTORIES": str(tmp_path),
        "GIT_AUTHOR_NAME": "release-reader-test",
        "GIT_AUTHOR_EMAIL": "release-reader-test@example.invalid",
        "GIT_COMMITTER_NAME": "release-reader-test",
        "GIT_COMMITTER_EMAIL": "release-reader-test@example.invalid",
    }.items():
        monkeypatch.setenv(name, value)

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(scratch), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    subprocess.run(["git", "init", "-q", str(scratch)], check=True, capture_output=True)
    # Refuse to write anything unless the scratch directory is its own repository.
    assert Path(git("rev-parse", "--absolute-git-dir")).resolve() == (scratch / ".git").resolve()
    (scratch / "README").write_text("before\n", encoding="utf-8")
    git("add", "README")
    git("commit", "-q", "-m", "before")
    git("tag", "v0.0.1")
    (scratch / "tools").mkdir()
    (scratch / "tools" / "nightly_verdicts.json").write_text('{"checks": {}}', encoding="utf-8")
    git("add", "tools")
    git("commit", "-q", "-m", "after")
    git("tag", "v0.0.2")

    read = _module.git_release_reader(str(scratch))
    assert read("v0.0.1") is None
    assert json.loads(read("v0.0.2") or "") == {"checks": {}}
    with pytest.raises(_module.VerdictCheckFailure):
        read("v9.9.9")
    with pytest.raises(_module.VerdictCheckFailure):
        read("--output=/tmp/x")


def test_a_git_failure_is_never_read_as_a_release_that_predates_the_file() -> None:
    """ "Predates" passes the check, so only an empty tree listing may mean it: a failing
    listing or read falls back to main's set (red when verdicts are missing), never to 0."""

    def run_failing(step: str) -> object:
        def run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if "rev-parse" in args:
                return subprocess.CompletedProcess(args, 0, "a" * 40 + "\n", "")
            if step in args:
                return subprocess.CompletedProcess(args, 128, "", "fatal: bad object")
            return subprocess.CompletedProcess(args, 0, "tools/nightly_verdicts.json\n", "")

        return run

    for step in ("ls-tree", "show"):
        read = _module.git_release_reader(".", run=run_failing(step))
        with pytest.raises(_module.VerdictCheckFailure):
            read("v0.0.70")
        assert _run([], reader=read) == 1, f"a failing git {step} passed the check"


# --- one list: what the lanes record is what the tool watches -------------------------


def test_the_lanes_record_exactly_the_checks_the_tool_watches() -> None:
    """A check a lane records and the tool does not know about is un-watched; a check the
    tool expects and no lane records is red forever. Both directions, from the lanes'
    own declarations (`NIGHTLY_VERDICTS`), not from a copy of them."""
    from importlib import import_module

    from data_engine.lanes import LANE_MODULES

    recorded = frozenset().union(*(getattr(import_module(m), "NIGHTLY_VERDICTS", ()) for m in LANE_MODULES))
    assert recorded, "no lane declares a nightly verdict"
    assert set(EXPECTED) == set(recorded), (
        f"tools/nightly_verdicts.json {sorted(set(EXPECTED) - recorded)} not recorded by any lane; "
        f"recorded but not watched: {sorted(recorded - set(EXPECTED))}"
    )


# --- one list per environment: the contract says which universes an environment runs ---


def _universe_checks() -> list[str]:
    return sorted(name for name in EXPECTED if "@" in name)


def _qqq_checks() -> list[str]:
    return [name for name in EXPECTED if name.endswith("@universe-list:qqq")]


def _sp500_checks() -> list[str]:
    return [name for name in EXPECTED if name.endswith("@universe-list:sp500")]


def test_the_per_universe_checks_of_the_qqq_universe_are_the_three_the_owner_named() -> None:
    assert _qqq_checks() == [
        "datahub_confidence_report@universe-list:qqq",
        "question_coverage@universe-list:qqq",
        "theme_purity@universe-list:qqq",
    ]


def test_production_is_not_asked_for_an_sp500_verdict_and_staging_is(capsys: pytest.CaptureFixture[str]) -> None:
    """Production leaves S&P 500 stopped; staging schedules QQQ and S&P 500 under #1651/#1661."""
    sp500 = set(_sp500_checks())
    verdicts = [v for v in _all_green() if v["check"] not in sp500]

    def run(environment: str) -> int:
        return check(
            URL,
            environment=environment,
            http_get=_health(verdicts),
            now=NOW,
            reader=_main_set,
            contract_reader=_main_contract,
        )

    assert run("production") == 0, capsys.readouterr().err
    assert run("prod") == 0, "the alias of production is production"
    assert run("staging") == 1
    err = capsys.readouterr().err
    assert all(f"{name}: no verdict at all" in err for name in sorted(sp500)), err


def test_a_report_that_holds_the_production_checks_only_is_green_in_production_with_the_expected_count(
    capsys: pytest.CaptureFixture[str],
) -> None:
    sp500 = set(_sp500_checks())
    verdicts = [v for v in _all_green() if v["check"] not in sp500]
    assert (
        check(
            URL,
            environment="production",
            http_get=_health(verdicts),
            now=NOW,
            reader=_main_set,
            contract_reader=_main_contract,
        )
        == 0
    )
    assert f"all {len(EXPECTED) - len(sp500)} nightly checks are on time" in capsys.readouterr().out


def _named_set(_ref: str) -> str:
    """A release that predates the universe records: it declares its per-universe checks by name."""
    declared = json.loads(_module.EXPECTATIONS_PATH.read_text(encoding="utf-8"))
    declared["checks"].update({name: {"cadence_hours": 24, "job": "j"} for name in _universe_checks()})
    del declared["per_universe"]
    return json.dumps(declared)


def test_a_release_that_predates_the_universe_records_is_asked_for_every_check_it_names() -> None:
    """The release that staging serves before this change records the QQQ checks: they stay bounded there."""
    old_contract = json.dumps({"environments": {"staging": {"strategy_universe": "topt"}}})
    verdicts = [v for v in _all_green() if v["check"] not in set(_qqq_checks())]

    for contract_reader in (lambda ref: old_contract, lambda ref: None):
        assert _run(verdicts, reader=_named_set, contract_reader=contract_reader) == 1
    assert _run(_all_green(), reader=_named_set, contract_reader=lambda ref: old_contract) == 0


def test_a_release_whose_checks_need_the_universe_records_and_whose_contract_has_none_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The per-universe checks name no universe: with no record to expand them over they would be missed."""
    old_contract = json.dumps({"environments": {"staging": {"strategy_universe": "topt"}}})
    assert _run(_all_green(), contract_reader=lambda ref: old_contract) == 1
    assert "holds no universe records" in capsys.readouterr().err


def test_an_unreadable_contract_fails_the_check(capsys: pytest.CaptureFixture[str]) -> None:
    def broken(ref: str) -> str:
        raise _module.VerdictCheckFailure(f"cannot read the contract at {ref}")

    assert _run(_all_green(), contract_reader=broken) == 1
    assert "cannot read the contract" in capsys.readouterr().err


def test_a_per_universe_check_is_dropped_only_where_its_universe_is_not_scheduled() -> None:
    expectations = {
        "theme_purity@universe-list:qqq": _module.Expectation("theme_purity@universe-list:qqq", 24, "j"),
        "theme_purity@topt": _module.Expectation("theme_purity@topt", 24, "j"),
        "runtime_shape": _module.Expectation("runtime_shape", 24, "j"),
    }
    kept = _module.expected_in(expectations, ["topt"])

    assert sorted(kept) == ["runtime_shape", "theme_purity@topt"]


def _contract_of(universes: object, *, staging: list[str], production: list[str]) -> str:
    """A contract whose environments schedule the given keys (``universes`` holds the records)."""
    return json.dumps(
        {
            "universes": universes,
            "environments": {
                name: {"universes": [{"key": key, "status": "scheduled"} for key in keys]}
                for name, keys in (("staging", staging), ("production", production))
            },
        }
    )


_RECORDS = {"topt": {"lane_name": "topt"}, "qqq": {"lane_name": "universe-list:qqq"}}


def test_the_alias_prod_reads_the_production_entry_of_the_contract() -> None:
    """A contract in which production schedules TOPT only and staging schedules TOPT and QQQ. The alias `prod`
    must drop the QQQ checks as `production` does; an alias that fell through to "unknown" would keep them."""
    contract = _contract_of(_RECORDS, staging=["topt", "qqq"], production=["topt"])

    expected = {
        environment: set(
            _module.expectations_for(
                "v0.0.70", _main_set, environment=environment, contract_reader=lambda ref: contract
            )[0]
        )
        for environment in ("staging", "production", "prod")
    }

    assert expected["prod"] == expected["production"]
    assert set(_qqq_checks()) <= expected["staging"]
    assert not set(_qqq_checks()) & expected["prod"]


def test_a_fourth_universe_of_the_contract_gets_its_per_universe_checks_without_an_edit_here() -> None:
    """The expansion reads the records: a universe added to the contract is watched, with no entry in the checks file."""
    records = {**_RECORDS, "dow": {"lane_name": "universe-list:dow"}}
    contract = _contract_of(records, staging=["topt"], production=["topt", "qqq", "dow"])

    production = _module.expectations_for(
        "v0.0.70", _main_set, environment="production", contract_reader=lambda ref: contract
    )[0]
    staging = _module.expectations_for(
        "v0.0.70", _main_set, environment="staging", contract_reader=lambda ref: contract
    )[0]

    assert {name for name in production if name.endswith("@universe-list:dow")} == {
        "datahub_confidence_report@universe-list:dow",
        "question_coverage@universe-list:dow",
        "theme_purity@universe-list:dow",
    }
    assert not {name for name in staging if name.endswith("@universe-list:dow")}


@pytest.mark.parametrize(
    "universes",
    [
        [1],
        "topt",
        [{"key": "topt"}],
        [{"status": "scheduled"}],
        [{"key": "topt", "status": "running"}],
        [{"key": 7, "status": "scheduled"}],
    ],
    ids=["entry-not-an-object", "not-a-list", "no-status", "no-key", "unknown-status", "key-not-text"],
)
def test_a_universe_list_the_tool_cannot_read_fails_the_check(universes: object) -> None:
    """Unknown is not green: a malformed list must not drop a check silently."""
    contract = json.dumps({"universes": _RECORDS, "environments": {"staging": {"universes": universes}}})

    with pytest.raises(_module.VerdictCheckFailure):
        _module.expectations_for("v0.0.70", _main_set, environment="staging", contract_reader=lambda ref: contract)


def _release_repo(tmp_path: Path, tag: str = "v0.0.70") -> Path:
    """A scratch git repository whose tag holds the expectations file and the contract of main."""

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            check=True,
            capture_output=True,
        )

    git("init", "-q")
    for relative in (_module.RELEASE_EXPECTATIONS_PATH, _module.RELEASE_CONTRACT_PATH):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text((REPO_ROOT / relative).read_text(encoding="utf-8"), encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "release")
    git("tag", tag)
    return tmp_path


def _health_without_sp500(reference: datetime):
    """Both environments report the production set (no S&P 500 checks), each 7 hours old at `reference`."""
    sp500 = set(_sp500_checks())
    verdicts = [
        {"check": name, "ran_at": (reference - timedelta(hours=7)).isoformat(), "ok": True, "summary": "ok"}
        for name in sorted(EXPECTED)
        if name not in sp500
    ]

    def get(url: str) -> tuple[int, str]:
        return 200, json.dumps(
            {
                "git_sha": "v0.0.70",
                "data_engine_git_sha": "v0.0.70",
                "governed_pointers": _fresh_pointers(("universe:topt-us-2026-03-31", "universe:qqq-us-2026-03-31")),
                "nightly_verdicts": verdicts,
            }
        )

    return get


def test_the_command_line_asks_each_environment_for_the_universes_its_release_schedules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through `main([...])`, the entry point of `truealpha_tools.nightly_verdicts`."""
    repo = _release_repo(tmp_path)
    health_get = _health_without_sp500(datetime.now(UTC))
    monkeypatch.setattr(_module, "_default_http_get", lambda url: health_get(url))

    def run(environment: str) -> int:
        return _module.main([URL, "--environment", environment, "--repo", str(repo)])

    assert run("production") == 0
    assert run("staging") == 1


def test_the_tool_and_the_contract_agree_on_which_checks_an_environment_expects() -> None:
    """The tool is stdlib only and cannot import the contract model. It reads the same JSON. Its rule and
    `EnvironmentContract.expects_verdict` must give one answer for every check and environment."""
    from truealpha_contracts.environment_contract import load_environment_contract

    contract = load_environment_contract()
    for environment in ("staging", "production", "prod"):
        expected, _ = _module.expectations_for(
            "v0.0.70", _main_set, environment=environment, contract_reader=_main_contract
        )
        assert expected is not None
        assert set(expected) == {name for name in EXPECTED if contract.expects_verdict(name, environment)}, environment


def test_the_lanes_record_in_each_environment_exactly_the_checks_the_tool_expects_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both sides read the contract: the lanes through `is_registered`, the tool through `expectations_for`.
    Staging expects TOPT, QQQ, and S&P 500; production expects TOPT and QQQ while S&P 500 stays stopped."""
    from importlib import import_module

    from data_engine.config import settings
    from data_engine.lanes import LANE_MODULES
    from data_engine.quality.nightly_verdicts import is_registered

    declared = frozenset().union(*(getattr(import_module(m), "NIGHTLY_VERDICTS", ()) for m in LANE_MODULES))
    for environment in ("staging", "production"):
        monkeypatch.setattr(settings, "environment", environment)
        recorded = {name for name in declared if is_registered(name, declared)}
        expected, _ = _module.expectations_for(
            "v0.0.70", _main_set, environment=environment, contract_reader=_main_contract
        )
        assert expected is not None
        assert set(expected) == recorded, (
            f"{environment}: expected but not recorded {sorted(set(expected) - recorded)}; "
            f"recorded but not expected {sorted(recorded - set(expected))}"
        )
    monkeypatch.setattr(settings, "environment", "production")
    assert not {name for name in declared if is_registered(name, declared)} & set(_sp500_checks())
    monkeypatch.setattr(settings, "environment", "staging")
    assert (set(_qqq_checks()) | set(_sp500_checks())) <= {name for name in declared if is_registered(name, declared)}


def test_the_market_data_check_is_watched_and_survives_a_weekend(capsys: pytest.CaptureFixture[str]) -> None:
    """#1131, #2010: the lane ticks on weekdays only, so Friday's verdict survives Monday; stale or fresh-red rows fail."""
    expectation = EXPECTED["market_data_freshness"]
    assert expectation.job == "market_data_refresh_pipeline"
    assert expectation.kind == "critical"
    friday_tick_to_monday_check_hours = 57.75
    rest = [v for v in _all_green() if v["check"] != "market_data_freshness"]

    weekend = rest + [_verdict("market_data_freshness", friday_tick_to_monday_check_hours)]
    assert _run(weekend) == 0, "Monday morning goes red on Friday's green verdict"

    stopped = rest + [_verdict("market_data_freshness", expectation.max_age_hours + 1)]
    assert _run(stopped) == 1, "a lane that stopped ticking is not noticed"

    red = rest + [_verdict("market_data_freshness", 2.0, ok=False, summary="failed: none: no bar")]
    assert _run(red) == 1, "a fresh red critical check must fail"
    assert "market_data_freshness: red since" in capsys.readouterr().err


def test_every_watched_check_names_a_deployed_job_and_a_valid_verdict_name() -> None:
    from data_engine.dagster_defs import defs
    from data_engine.quality.nightly_verdicts import is_valid_name

    jobs = {job.name for job in defs.jobs or ()}
    for name, expectation in EXPECTED.items():
        assert is_valid_name(name), f"{name} would be refused by ops.nightly_verdicts' check constraint"
        assert expectation.job in jobs, f"{name} names job {expectation.job!r}, which the deployed root lacks"
        assert expectation.cadence_hours > 0


def test_every_watched_job_is_scheduled() -> None:
    """A verdict whose job is not scheduled can only ever go stale."""
    from data_engine.dagster_defs import defs

    scheduled = {schedule.job_name for schedule in defs.schedules or ()}
    for name, expectation in EXPECTED.items():
        assert expectation.job in scheduled, f"{name}: job {expectation.job} has no schedule in the deployed root"


# --- a check that is new in this environment (#876 follow-up) ----------------


def test_a_check_first_expected_recently_is_pending_not_missing(capsys: pytest.CaptureFixture[str]) -> None:
    """v0.0.74 on staging, 10:20 UTC: nine checks were declared by the release just deployed
    and none had had its first tick, so the check was red on all nine for a release that was
    fine. A check whose first declaring deploy here is younger than its bound is pending."""
    verdicts = [entry for entry in _all_green() if entry["check"] != "model_key_health"]
    seen: list[tuple[str, str]] = []

    def first_declared(check: str, release: str) -> datetime:
        seen.append((check, release))
        return NOW - timedelta(hours=1)

    assert _run(verdicts, first_declared=first_declared) == 0
    out = capsys.readouterr().out
    assert "pending: model_key_health: no verdict yet" in out
    assert seen == [("model_key_health", "v0.0.70")], (
        "the grace is asked only for the missing check, at the served release"
    )


def test_a_check_expected_here_longer_than_its_bound_is_still_missing(capsys: pytest.CaptureFixture[str]) -> None:
    verdicts = [entry for entry in _all_green() if entry["check"] != "model_key_health"]
    assert _run(verdicts, first_declared=lambda _check, _release: NOW - timedelta(hours=49)) == 1
    assert "model_key_health: no verdict at all" in capsys.readouterr().err


def test_an_unknown_first_declaration_gives_no_grace(capsys: pytest.CaptureFixture[str]) -> None:
    verdicts = [entry for entry in _all_green() if entry["check"] != "model_key_health"]
    assert _run(verdicts, first_declared=lambda _check, _release: None) == 1
    assert "model_key_health: no verdict at all" in capsys.readouterr().err


def test_the_grace_never_excuses_a_red_or_stale_verdict() -> None:
    """Pending is for a check with NO row; a fact check that went quiet or stale fails on age."""
    recent = lambda _check, _release: NOW - timedelta(minutes=5)  # noqa: E731
    fact_check = "theme_purity@topt"
    base_fact = [entry for entry in _all_green() if entry["check"] != fact_check]
    assert _run([*base_fact, _verdict(fact_check, 1, ok=False, summary="failed: x")], first_declared=recent) == 0
    assert _run([*base_fact, _verdict(fact_check, 60)], first_declared=recent) == 1


def _git(log: str = "", *, log_code: int = 0):
    calls: list[list[str]] = []

    def run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, log_code, log, "")

    return run, calls


INTRODUCED = "a" * 40 + " 2026-09-16T10:00:00+00:00\n" + "b" * 40 + " 2026-09-16T11:00:00+00:00\n"


def test_first_declared_is_the_earliest_introducing_commit_in_the_release_lineage() -> None:
    run, calls = _git(INTRODUCED)
    since = _module.first_declared_at(
        "model_key_health",
        release="v0.0.75",
        run=run,
    )
    assert since == datetime(2026, 9, 16, 10, 0, tzinfo=UTC)
    log = calls[0]
    assert log[log.index("-S") + 1] == '"model_key_health"', "the pickaxe must match the quoted key, not a substring"
    assert "v0.0.75" in log and log[-1] == "tools/nightly_verdicts.json"


@pytest.mark.parametrize(
    "run",
    [
        pytest.param(_git("")[0], id="never-introduced"),
        pytest.param(_git(INTRODUCED, log_code=128)[0], id="git-log-fails"),
        pytest.param(_git("malformed\n")[0], id="malformed-log"),
    ],
)
def test_first_declared_is_unknown_whenever_a_step_cannot_be_shown(run: object) -> None:
    assert _module.first_declared_at("model_key_health", release="v0.0.75", run=run) is None


_CRON_GAP_WINDOW_DAYS = 1461
_CRON_WINDOW_START = datetime(2024, 1, 1, tzinfo=UTC)
_CRON_NAMES = {
    "month": {
        n: i
        for i, n in enumerate(("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1)
    },
    "dow": {n: i for i, n in enumerate(("SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"))},
}
_CRON_RANGES = {"minute": (0, 59), "hour": (0, 23), "dom": (1, 31), "month": (1, 12), "dow": (0, 7)}


def _cron_value(token: str, field: str) -> int:
    low, high = _CRON_RANGES[field]
    if token.isdigit():
        num = int(token)
        if not low <= num <= high:
            raise ValueError(f"{field}: {token!r} is outside {low}-{high}")
        return num
    num = _CRON_NAMES.get(field, {}).get(token.upper())
    if num is None:
        raise ValueError(f"{field}: {token!r} is not a number")
    return num


def _cron_field_values(text: str, field: str) -> set[int]:
    low, high = _CRON_RANGES[field]
    out: set[int] = set()
    for elem in text.split(","):
        span, _, step_text = elem.partition("/")
        if step_text and not step_text.isdigit():
            raise ValueError(f"{field}: step {step_text!r} is not a number")
        step = int(step_text) if step_text else 1
        if step < 1:
            raise ValueError(f"{field}: step must be at least 1")
        if span == "*":
            first, last = low, (6 if field == "dow" else high)
        elif "-" in span:
            a, _, b = span.partition("-")
            first, last = _cron_value(a, field), _cron_value(b, field)
        else:
            first = _cron_value(span, field)
            last = high if step_text else first
        if first > last:
            raise ValueError(f"{field}: range {span!r} runs backwards")
        out.update(range(first, last + 1, step))
    return out


def _largest_gap(crons: list[str]) -> timedelta:
    """Return the largest gap between consecutive fire times across ``crons``."""
    if not crons:
        raise ValueError("the workflow has no cron")
    day_times: dict[int, set[int]] = {}
    for expr in crons:
        parts = expr.split()
        if len(parts) != 5:
            raise ValueError(f"cron {expr!r} has {len(parts)} fields, not 5")
        mins, hrs, doms, months, dows = (
            _cron_field_values(p, f) for p, f in zip(parts, ("minute", "hour", "dom", "month", "dow"), strict=True)
        )
        if 7 in dows:
            dows = (dows - {7}) | {0}
        both = parts[2] != "*" and parts[4] != "*"
        cursor = _CRON_WINDOW_START
        for idx in range(_CRON_GAP_WINDOW_DAYS):
            dm, dw = cursor.day in doms, cursor.isoweekday() % 7 in dows
            if cursor.month in months and ((dm or dw) if both else (dm and dw)):
                day_times.setdefault(idx, set()).update(h * 60 + m for h in hrs for m in mins)
            cursor += timedelta(days=1)
    ordered = [d * 1440 + m for d in sorted(day_times) for m in sorted(day_times[d])]
    if len(ordered) < 2:
        raise ValueError("the schedule fires fewer than twice in the sample window")
    return timedelta(minutes=max(b - a for a, b in zip(ordered, ordered[1:], strict=False)))


def test_every_declared_cadence_is_its_jobs_schedule_period() -> None:
    """The bound is twice the declared cadence, so a declared cadence that drifts from the
    Dagster cron makes the check either blind (too long) or noisy (too short). Measured from
    the deployed root's own schedules with the cron reader."""
    from data_engine.dagster_defs import defs

    crons: dict[str, list[str]] = {}
    for schedule in defs.schedules or ():
        assert schedule.execution_timezone in (None, "UTC"), f"{schedule.name} is not on UTC"
        expressions = (
            [schedule.cron_schedule] if isinstance(schedule.cron_schedule, str) else list(schedule.cron_schedule)
        )
        crons.setdefault(schedule.job_name, []).extend(expressions)
    for name, expectation in EXPECTED.items():
        gap = _largest_gap(crons[expectation.job])
        assert gap == timedelta(hours=expectation.cadence_hours), (
            f"{name}: declared cadence {expectation.cadence_hours} h, but job {expectation.job} fires every {gap}"
        )


def test_cron_treats_step_expressions_as_restricted_fields() -> None:
    """Only literal '*' is unrestricted in cron; step expressions like '*/2' restrict DOM/DOW."""
    # "0 0 */2 * 1" restricts both DOM (odd days) and DOW (Mondays), so even Mondays fire via OR -> max gap <= 2 days.
    assert _largest_gap(["0 0 */2 * 1"]) == timedelta(days=2)


def test_a_missing_binary_is_no_grace_not_a_crash() -> None:
    """Review on #901: an exec failure (no `git`) must fall back like any other step."""

    def no_git(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("git")

    assert _module.first_declared_at("model_key_health", release="v0.0.75", run=no_git) is None


class _ProofConnection:
    """A connection whose every read answers `rows` (the `mart.served_head` rows the proof reads)
    and names `environment` as this database's environment. `error` makes every read fail."""

    isolation_level = None
    read_only = None

    def __init__(self, rows: list[tuple[object, ...]], environment: str = "staging", error: Exception | None = None):
        self._rows = rows
        self._environment = environment
        self._error = error

    def __enter__(self) -> _ProofConnection:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def execute(self, _sql: str, _params: tuple[object, ...] = ()) -> _ProofConnection:
        if self._error is not None:
            raise self._error
        return self

    def fetchall(self) -> list[tuple[object, ...]]:
        return self._rows

    def fetchone(self) -> tuple[object, ...] | None:
        return (self._environment,)


def _patched_proof(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Patch the surface proof's other inputs; return the verdict rows it records."""
    from data_engine.lanes import quality
    from data_engine.quality import nightly_verdicts, surface_proof

    recorded: list[dict[str, object]] = []
    monkeypatch.setattr(nightly_verdicts, "record", lambda name, **kw: recorded.append({"check": name, **kw}))
    monkeypatch.setattr(quality, "settling", lambda *_a, **_k: {})
    run = "capture-run:" + "a" * 64
    monkeypatch.setattr(
        surface_proof,
        "prove",
        lambda *_a, **_k: (surface_proof.SurfaceVerdict("rankings", "strategy-run-repository.ts", run, run),),
    )
    return recorded


FRESH_TOPT = ("universe:topt-us-2026-03-31", "fresh", "available", None)
STALE_MANUAL_SP500 = ("universe:sp500-us-2026-09-30", "stale", "available", "older_than_3d")


def test_quality_surface_proof_requires_fresh_served_head(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1299, #54: quality.run_report_surface_proof requires mart.served_head.freshness == 'fresh'
    before outputting '"status": "pass"'."""
    import dagster as dg
    import psycopg
    from data_engine.lanes import quality

    recorded = _patched_proof(monkeypatch)

    # 1. A fresh scheduled head -> returns JSON with "status": "pass"
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _ProofConnection([FRESH_TOPT]))
    out = quality.run_report_surface_proof(dg.build_op_context())
    assert json.loads(out)["status"] == "pass"
    assert recorded[-1]["ok"] is True

    # 2. Unscheduled stale SP500 head in production, beside a fresh scheduled head -> ignored per #1256
    monkeypatch.setattr(
        psycopg,
        "connect",
        lambda *_a, **_k: _ProofConnection([STALE_MANUAL_SP500, FRESH_TOPT], environment="production"),
    )
    out_prod = quality.run_report_surface_proof(dg.build_op_context())
    assert json.loads(out_prod)["status"] == "pass"
    assert recorded[-1]["ok"] is True

    # 3. Stale scheduled served_head -> records ok=False fact without raising dg.Failure
    monkeypatch.setattr(
        psycopg,
        "connect",
        lambda *_a, **_k: _ProofConnection([("universe:topt-us-2026-03-31", "stale", "available", "older_than_3d")]),
    )
    stale_out = quality.run_report_surface_proof(dg.build_op_context())
    assert json.loads(stale_out)["status"] == "fail"
    assert recorded[-1]["ok"] is False
    assert "stale served_head" in str(recorded[-1]["summary"])


@pytest.mark.parametrize(
    ("rows", "environment"),
    [
        pytest.param([], "staging", id="no-head-at-all"),
        pytest.param([STALE_MANUAL_SP500], "production", id="only-a-head-with-no-schedule-here"),
    ],
)
def test_the_surface_proof_fails_closed_without_a_scheduled_head(
    monkeypatch: pytest.MonkeyPatch, rows: list[tuple[object, ...]], environment: str
) -> None:
    """#28 V3: unknown is not OK. Zero scheduled heads in `mart.served_head` records a red fact."""
    import dagster as dg
    import psycopg
    from data_engine.lanes import quality

    recorded = _patched_proof(monkeypatch)
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _ProofConnection(rows, environment=environment))

    out = quality.run_report_surface_proof(dg.build_op_context())
    assert json.loads(out)["status"] == "fail"
    assert recorded[-1]["ok"] is False
    assert "no scheduled governed head" in str(recorded[-1]["summary"])


def test_the_surface_proof_fails_closed_when_the_served_head_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unreadable `mart.served_head` is the other unknown state. The read raises, and the
    verdict records red."""
    import dagster as dg
    import psycopg
    from data_engine.lanes import quality

    recorded = _patched_proof(monkeypatch)
    error = psycopg.errors.UndefinedTable("relation mart.served_head does not exist")
    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_k: _ProofConnection([], error=error))

    with pytest.raises(psycopg.errors.UndefinedTable):
        quality.run_report_surface_proof(dg.build_op_context())
    assert recorded[-1]["ok"] is False


def test_nightly_verdicts_default_http_get_sends_ops_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    captured_headers: list[dict[str, str]] = []

    class _Resp:
        status_code = 200
        content = b'{"status":"ok"}'

    class _FakeClient:
        def __init__(self, **kwargs: object) -> None:
            raw_headers = kwargs.get("headers")
            self._headers = {
                str(k).lower(): str(v) for k, v in (raw_headers.items() if hasattr(raw_headers, "items") else ())
            }

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def get(self, url: str) -> _Resp:
            del url
            captured_headers.append(self._headers)
            return _Resp()

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    nv_status, nv_body = _module._default_http_get("https://truealpha-staging.example.test/api/health")
    assert nv_status == 200 and "ok" in nv_body
    assert captured_headers[0]["user-agent"] == "truealpha-ops-audit/1.0"


def test_governed_pointers_enforcement(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(_all_green(), governed_pointers=[]) == 1
    assert "governed_pointers is missing or empty" in capsys.readouterr().err

    assert _run(_all_green(), governed_pointers="unknown") == 1
    assert "governed_pointers is missing or empty" in capsys.readouterr().err

    stale_topt = [
        {"universe_id": "universe:topt-us-2026-03-31", "freshness": "stale", "availability": "available"},
        {"universe_id": "universe:qqq-us-2026-03-31", "freshness": "fresh", "availability": "available"},
    ]
    assert _run(_all_green(), governed_pointers=stale_topt) == 1
    assert "freshness='stale'" in capsys.readouterr().err

    missing_qqq = [{"universe_id": "universe:topt-us-2026-03-31", "freshness": "fresh", "availability": "available"}]
    assert _run(_all_green(), governed_pointers=missing_qqq) == 1
    assert "missing pointer for scheduled lane universe-list:qqq" in capsys.readouterr().err


def test_check_governed_pointers_flag_enforces_strict_pointer_freshness(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _release_repo(tmp_path)
    sp500 = set(_sp500_checks())
    verdicts = [
        {"check": name, "ran_at": (datetime.now(UTC) - timedelta(hours=2)).isoformat(), "ok": True, "summary": "ok"}
        for name in sorted(EXPECTED)
        if name not in sp500
    ]

    def _get_with_pointers(pointers: object):
        def _get(_url: str) -> tuple[int, str]:
            return 200, json.dumps(
                {
                    "git_sha": "v0.0.70",
                    "data_engine_git_sha": "v0.0.70",
                    "governed_pointers": pointers,
                    "nightly_verdicts": verdicts,
                }
            )

        return _get

    reader = _module.git_release_reader(str(repo))
    contract_reader = _module.git_release_reader(str(repo), path=_module.RELEASE_CONTRACT_PATH)

    for bad_pointers, expected_err in (
        ("unknown", "governed_pointers is missing or empty"),
        ([], "governed_pointers is missing or empty"),
        (
            [{"universe_id": "universe:topt-us-2026-06-30", "freshness": "stale", "availability": "available"}],
            "freshness='stale'",
        ),
    ):
        assert (
            check(
                URL,
                environment="production",
                http_get=_get_with_pointers(bad_pointers),
                reader=reader,
                contract_reader=contract_reader,
                check_governed_pointers=True,
            )
            == 1
        )
        assert expected_err in capsys.readouterr().err


def test_hook_runner_import_requires_only_stdlib_and_infra2_sdk() -> None:
    """infra2's hook-venv installs only infra2-sdk (no pydantic_settings, psycopg, or boto3)."""
    import sys

    script = """
import sys

BLOCKED = frozenset({"pydantic_settings", "psycopg", "boto3"})

class _Blocker:
    def find_spec(self, fullname, path, target=None):
        if fullname.split(".", 1)[0] in BLOCKED:
            raise ModuleNotFoundError(f"blocked in hook-venv contract test: {fullname}", name=fullname)
        return None

sys.meta_path.insert(0, _Blocker())

import truealpha_tools.data_engine_sha
import truealpha_tools.nightly_verdicts as nv

assert nv.resolve_environment_tier("production").value == "production"
assert nv.resolve_environment_tier("branch-main").value == "preview"
print("hook-venv import ok")
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "common" / "runtime" / "src")
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "hook-venv import ok" in proc.stdout
