"""scripts/walk_junit.py decides whether the walk of the built images passed."""

from __future__ import annotations

import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts/walk_junit.py"
PASSING = "  fact [member] /research/rankings (populated): 3 table row(s)\nok   [member] /research/rankings\n"


def _run(tmp_path: Path, *walks: tuple[str, int]) -> tuple[int, int, int]:
    """(exit code, passed test cases, failed test cases) of the report of these walks."""
    argv = [sys.executable, "-I", str(SCRIPT), "--junit", str(tmp_path / "junit.xml")]
    for index, (log, exit_code) in enumerate(walks):
        path = tmp_path / f"walk{index}.log"
        path.write_text(log, encoding="utf-8")
        argv += ["--walk", f"walk{index}", str(path), str(exit_code)]
    result = subprocess.run(argv, capture_output=True, text=True)
    cases = list(ET.parse(tmp_path / "junit.xml").getroot().iter("testcase"))
    failed = sum(1 for case in cases if case.find("failure") is not None)
    return result.returncode, len(cases) - failed, failed


def test_each_walked_step_of_a_green_walk_passes(tmp_path: Path) -> None:
    assert _run(tmp_path, (PASSING, 0), (PASSING, 0)) == (0, 2, 0)


def test_a_failed_step_fails_the_report(tmp_path: Path) -> None:
    log = PASSING + "FAIL [member] /research/themes — HTTP 500; \x1b[31mconsole.error\x1b[0m\n"
    assert _run(tmp_path, (log, 1)) == (1, 1, 1)


@pytest.mark.parametrize("log", ["", "login failed for administrator: 401\n"])
@pytest.mark.parametrize("exit_code", [0, 2])
def test_a_walk_that_ran_no_step_is_not_a_pass(tmp_path: Path, log: str, exit_code: int) -> None:
    assert _run(tmp_path, (PASSING, 0), (log, exit_code)) == (1, 1, 1)


def test_a_walk_that_crashes_after_green_steps_fails(tmp_path: Path) -> None:
    assert _run(tmp_path, (PASSING + "Error: browser has been closed\n", 1)) == (1, 1, 1)
