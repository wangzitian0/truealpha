"""A7 api_call_ledger bypass guard and credential redaction contract (#729)."""

import ast
from pathlib import Path

import pytest
from data_engine.datahub.fetch_key import FetchKey
from data_engine.sources import gateway

pytestmark = [pytest.mark.gate, pytest.mark.deps]
SRC = Path(__file__).resolve().parents[1] / "src" / "data_engine"
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_VERBS = frozenset({"get", "post", "put", "patch", "delete", "head", "options", "request", "stream", "send"})
_GW, _BAD = (
    frozenset({"record_call", "http_get", "http_post"}),
    frozenset({"urlopen", "OpenQuoteContext", "OpenTradeContext"}),
)


def _scan(roots: tuple[Path, ...]) -> tuple[list[str], int, int]:
    findings, files, calls = [], 0, 0
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            files += 1
            in_src = root == SRC and path.relative_to(root).parts[0] == "sources"
            for node in (n for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))) if isinstance(n, ast.Call)):
                fn, attr = node.func, getattr(node.func, "attr", None)
                own = getattr(getattr(fn, "value", None), "id", None)
                bad_req = (own == "httpx" and attr in _VERBS) or (own == "requests" and attr in _VERBS | {"Session"})
                if not in_src and (bad_req or attr in _BAD or (isinstance(fn, ast.Name) and fn.id in _BAD)):
                    findings.append(f"{path.name}:{node.lineno}")
                if attr in _GW or (isinstance(fn, ast.Name) and fn.id in _GW):
                    calls += 1
                    if not any(kw.arg == "identity" for kw in node.keywords):
                        findings.append(f"{path.name}:{node.lineno}")
    return findings, files, calls


def test_a7_no_vendor_call_bypasses_gateway(call_ledger, tmp_path: Path) -> None:
    findings, files, calls = _scan((SRC, SCRIPTS))
    assert files > 0 and calls > 0 and findings == [], findings
    (tmp_path / "b.py").write_text("import urllib.request\nurllib.request.urlopen('https://x.invalid')\n")
    assert len(_scan((tmp_path,))[0]) == 1
    key = FetchKey("twelvedata", "eod", "symbol:TEST", "2026-10-27")
    with gateway.record_call(
        "twelvedata", "eod", caller="test", request_uri="https://x?apikey=s3cret", identity=key
    ) as c:
        c.observe(status_code=200, body=b"{}")
    assert len(call_ledger) == 1 and "s3cret" not in (call_ledger[0].request_uri or "")
