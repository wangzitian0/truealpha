"""Test configuration for llm-service.

`MCP_ALLOWED_HOSTS` was set at module import in test_health.py, which mutates
process state for the whole session and makes ordering matter (review). An
autouse fixture scopes it to the tests that need it and leaves the question
"does the deployed service need this configured" where it belongs — in the
deployment, not hidden in a test module's import side effect.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

_CONTRACTS_TESTS = str(Path(__file__).resolve().parents[3] / "common" / "contracts" / "tests")
if _CONTRACTS_TESTS not in sys.path:
    sys.path.insert(0, _CONTRACTS_TESTS)


#: The SDK module's clock in these tests. It starts far above any machine uptime.
_HEALTH_CLOCK = [1e9]


@pytest.fixture(autouse=True)
def health_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The SDK keeps the `/health` result for 5 s. The clock stands still inside a test and is
    60 s later in the next one, so a test never reads the result of the test before it. A test
    moves time with `health_clock[0] += seconds`."""
    import infra2_sdk.service as sdk_service

    _HEALTH_CLOCK[0] += 60.0
    clock = SimpleNamespace(monotonic=lambda: _HEALTH_CLOCK[0], perf_counter=time.perf_counter)
    monkeypatch.setattr(sdk_service, "time", clock)
    return _HEALTH_CLOCK


@pytest.fixture(autouse=True)
def mcp_allowed_hosts() -> Iterator[None]:
    """FastMCP's DNS-rebinding protection rejects non-localhost Host headers;
    TestClient sends `testserver`."""
    previous = os.environ.get("MCP_ALLOWED_HOSTS")
    os.environ["MCP_ALLOWED_HOSTS"] = '["testserver","localhost"]'
    yield
    if previous is None:
        os.environ.pop("MCP_ALLOWED_HOSTS", None)
    else:
        os.environ["MCP_ALLOWED_HOSTS"] = previous


@pytest.fixture(autouse=True)
def isolate_ambient_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """When DATABASE_URL is unset, tests must not connect to ambient localhost:5432 (#1197)."""
    if "DATABASE_URL" not in os.environ:
        from llm_service.config import settings

        monkeypatch.setattr(settings, "database_url", "postgresql://127.0.0.1:1/unreachable")
