#!/usr/bin/env python3
"""Write the JUnit report of one or more runs of apps/app-web/e2e/walk-tree.mjs.

A step is an `ok   [...]` or `FAIL [...]` line of the walk. A walk fails when a step failed,
when it exited non-zero, or when it ran no step: exit 0 with nothing walked is not a pass.
"""

from __future__ import annotations

import argparse
import re
import sys
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path

_STEP_RE = re.compile(r"(ok {3}|FAIL )(\[.*)")
# XML 1.0 cannot hold these; Playwright errors carry terminal colour codes.
_NOT_XML_RE = re.compile(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _cases(log: str, exit_code: int) -> list[tuple[str, str]]:
    """(test name, failure message; empty when it passed) of one walk."""
    cases: list[tuple[str, str]] = []
    for line in _NOT_XML_RE.sub("", log).splitlines():
        if not (step := _STEP_RE.match(line)):
            continue
        name, _, detail = step.group(2).partition(" — ")
        cases.append((name, "" if step.group(1).startswith("ok") else detail or name))
    if not cases:
        cases.append(("walk", f"the walk ran no step (exit {exit_code})"))
    elif exit_code and not any(failure for _, failure in cases):
        cases.append(("walk", f"the walk exited {exit_code} with no failed step"))
    return cases


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--junit", type=Path, required=True)
    parser.add_argument("--walk", nargs=3, action="append", required=True, metavar=("NAME", "LOG", "EXIT_CODE"))
    args = parser.parse_args(argv)

    root = ET.Element("testsuites")
    failed = 0
    for walk, log, exit_code in args.walk:
        suite = ET.SubElement(root, "testsuite", name=walk)
        cases = _cases(Path(log).read_text(encoding="utf-8", errors="replace"), int(exit_code))
        for name, failure in cases:
            case = ET.SubElement(suite, "testcase", classname=f"walk.{walk}", name=name)
            if failure:
                failed += 1
                ET.SubElement(case, "failure", message=failure)
                print(f"::error::{walk} walk: {name}: {failure}", file=sys.stderr)
        suite.set("tests", str(len(cases)))
        suite.set("failures", str(sum(1 for _, failure in cases if failure)))
    ET.ElementTree(root).write(args.junit, encoding="utf-8", xml_declaration=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
