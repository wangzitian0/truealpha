"""A tick holds no issuer profile row while it captures (#2154).

A tick runs in one transaction. `build_route` of the SEC adapter upserted the profiles before the
capture, so every written row stayed locked until the capture committed, about 35 minutes on
Production, and a second tick that wrote the same issuer failed with `LockNotAvailable`. Skipping
unchanged profiles narrows this; a first or changed profile still locked its row.

The tick below is the real `run_capture_pipeline`. Only the SEC registry read and the capture
itself are replaced: the capture is the place where the second tick starts.

Each test uses a database of its own, because a test commits and holds a second connection.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime

import psycopg
import pytest
from data_engine.config import settings
from data_engine.datahub import quality_report
from data_engine.datahub.capture_core import composition, issuer_registry
from data_engine.datahub.capture_core.issuer_registry import (
    IssuerClassification,
    RegistryReading,
    persist_issuer_profiles,
)
from data_engine.sources import sec
from factors.snapshot_inputs import OperatingBranch
from truealpha_runtime.testing import isolated_test_database

pytestmark = pytest.mark.deps

CUTOFF = datetime(2026, 12, 1, 23, 0, tzinfo=UTC)
CLASSIFICATION = IssuerClassification(operating_branch=OperatingBranch.NON_FINANCIAL, sic="3571")


class _CaptureDied(RuntimeError):
    pass


class _EveryTicker(dict[str, int]):
    """An SEC ticker index that answers for any ticker, one CIK each."""

    def __contains__(self, ticker: object) -> bool:
        return True

    def __missing__(self, ticker: str) -> int:
        self[ticker] = len(self) + 1
        return self[ticker]


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    with isolated_test_database("issuercommit") as url:
        monkeypatch.setattr(settings, "database_url", url)
        monkeypatch.setattr(settings, "external_call_ledger", "off")
        index = _EveryTicker()
        monkeypatch.setattr(sec, "ticker_cik_index", lambda: index)
        monkeypatch.setattr(
            issuer_registry,
            "resolve_issuer_classifications",
            lambda ciks: RegistryReading(classifications=dict.fromkeys(ciks.values(), CLASSIFICATION)),
        )
        yield url


def _profile_count(database: str) -> int:
    with psycopg.connect(database) as connection:
        row = connection.execute("select count(*) from staging.issuer_profiles").fetchone()
    assert row is not None
    return int(row[0])


def _tick(
    database: str, monkeypatch: pytest.MonkeyPatch, during_capture: Callable[[Mapping[str, tuple[str, ...]]], None]
) -> None:
    """One tick on its own connection; `during_capture` runs while its transaction is open."""
    planned: list[composition.PlannedRun] = []
    plan_and_persist = composition.plan_and_persist

    def recording_plan(*args: object, **kwargs: object) -> composition.PlannedRun:
        planned.append(plan_and_persist(*args, **kwargs))  # type: ignore[arg-type]
        return planned[-1]

    def capture(*_args: object, **_kwargs: object) -> object:
        during_capture(planned[-1].coordinates)
        return type("Report", (), {"halted": False, "halt_reason": None})()

    monkeypatch.setattr(composition, "plan_and_persist", recording_plan)
    monkeypatch.setattr(composition, "run_capture", capture)
    with psycopg.connect(database) as connection:
        composition.register_release_manifest(connection)
        composition.run_capture_pipeline(connection, cutoff=CUTOFF, version="issuer-commit")


def _issuer_ids_by_cik(coordinates: Mapping[str, tuple[str, ...]]) -> dict[int, list[str]]:
    """The same issuers as the first tick, under made-up CIK numbers: the row key is the issuer id."""
    issuers = sorted({coordinate[0] for coordinate in coordinates.values()})
    return {cik: [issuer] for cik, issuer in enumerate(issuers, start=1)}


@pytest.mark.parametrize("moment", ["capture", "quality report"])
def test_a_second_tick_writes_the_same_profiles_while_the_first_one_is_open(
    database: str, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    written: list[int] = []

    def second_tick(coordinates: Mapping[str, tuple[str, ...]]) -> None:
        issuers = _issuer_ids_by_cik(coordinates)
        with psycopg.connect(database, options="-c lock_timeout=1000") as second:
            # Before the fix this waited for the first tick's uncommitted rows until lock_timeout.
            written.append(
                persist_issuer_profiles(
                    second,
                    classifications=dict.fromkeys(issuers, CLASSIFICATION),
                    issuer_ids_by_cik=issuers,
                    knowable_at=CUTOFF,
                )
            )

    during_capture = second_tick
    if moment == "quality report":
        # The report of a degraded run reads stored objects, so it can take long (#2154).
        coordinates_seen: list[Mapping[str, tuple[str, ...]]] = []
        during_capture = coordinates_seen.append
        build_report = quality_report.build_report

        def report_after_a_second_tick(connection: psycopg.Connection, run_id: str) -> object:
            second_tick(coordinates_seen[0])
            return build_report(connection, run_id)

        monkeypatch.setattr(quality_report, "build_report", report_after_a_second_tick)

    # The replaced capture resolves no obligation, so the tick records a degraded run and commits it.
    with pytest.raises(composition.CaptureNotPublishableError):
        _tick(database, monkeypatch, during_capture)

    assert written[0] > 0
    assert _profile_count(database) == written[0]


def test_the_profiles_of_a_tick_commit_with_the_tick_and_not_before(
    database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_during_capture: list[int] = []

    def observe(_coordinates: Mapping[str, tuple[str, ...]]) -> None:
        seen_during_capture.append(_profile_count(database))

    with pytest.raises(composition.CaptureNotPublishableError):
        _tick(database, monkeypatch, observe)

    assert seen_during_capture == [0]
    assert _profile_count(database) > 0


def test_a_tick_that_dies_in_the_capture_leaves_no_profile(database: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """An issuer id can be one that this tick minted, so its profile must not outlive a rollback."""

    def die(_coordinates: Mapping[str, tuple[str, ...]]) -> None:
        raise _CaptureDied

    with pytest.raises(_CaptureDied):
        _tick(database, monkeypatch, die)

    assert _profile_count(database) == 0
