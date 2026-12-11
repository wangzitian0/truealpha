"""Tests for non-blocking LLM semantic auditor and task yield tracker (#2026)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from data_engine.quality import llm_semantic_audit, output_invariants
from data_engine.sources import gateway, llm

pytestmark = pytest.mark.contract


class _FakeConn:
    def __init__(self, answers: dict[str, Any]) -> None:
        self._answers = answers
        self._rows: list[tuple[Any, ...]] = []

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _FakeConn:
        norm = " ".join(sql.split())
        if norm.startswith("select to_regclass("):
            table = str(params[0])
            exists = self._answers.get("tables", {}).get(table, True)
            self._rows = [(exists,)]
            return self
        if "from staging.model_invocations" in norm and "group by standard" in norm:
            self._rows = list(self._answers.get("yield_rows", []))
            return self
        if "from staging.company_guidance_facts" in norm and "count(*)" in norm:
            self._rows = [(int(self._answers.get("persisted_guidance", 0)),)]
            return self
        if "from mart.research_card_artifacts" in norm and "count(*)" in norm:
            self._rows = [(int(self._answers.get("persisted_cards", 0)),)]
            return self
        if "from staging.entity_relations" in norm and "count(*)" in norm:
            self._rows = [(int(self._answers.get("persisted_supply_chain", 0)),)]
            return self
        if "from staging.issuer_segment_revenue_facts" in norm and "count(*)" in norm:
            self._rows = [(int(self._answers.get("persisted_segments", 0)),)]
            return self
        if "from staging.model_invocations where standard =" in norm:
            self._rows = list(self._answers.get("zero_yield_samples", []))
            return self
        if "from staging.company_guidance_facts order by" in norm:
            self._rows = list(self._answers.get("guidance_samples", []))
            return self
        if "from mart.research_card_artifacts where" in norm:
            self._rows = list(self._answers.get("card_samples", []))
            return self
        if "from staging.entity_relations where relation_type" in norm:
            self._rows = list(self._answers.get("supply_samples", []))
            return self
        if "from staging.issuer_segment_revenue_facts order by" in norm:
            self._rows = list(self._answers.get("segment_samples", []))
            return self
        self._rows = []
        return self

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


class _FakeTransport:
    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, _url: str, _headers: dict[str, str], body: bytes) -> tuple[int, bytes]:
        self.calls.append(json.loads(body))
        idx = min(len(self.calls) - 1, len(self.responses) - 1)
        payload = {
            "model": "glm-5.3-flash",
            "choices": [{"finish_reason": "stop", "message": {"content": self.responses[idx]}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20},
        }
        return 200, json.dumps(payload).encode()


def test_collect_task_yield_flags_zero_yield_task() -> None:
    conn = _FakeConn(
        {
            "yield_rows": [
                ("company_guidance", 4, 4, 0, 0),
                ("xhs_card", 5, 5, 0, 0),
                ("employees_total", 10, 6, 4, 0),
            ],
            "persisted_guidance": 0,
            "persisted_cards": 5,
        }
    )
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    result, stats = llm_semantic_audit.collect_task_yield(conn, now=now)

    assert result.invariant_id == "llm-semantic-yield"
    assert result.kind == "fact"
    assert result.population == 3
    assert result.violation_count == 1

    by_std = {row.standard: row for row in stats}
    assert by_std["company_guidance"].zero_yield is True
    assert by_std["xhs_card"].zero_yield is False
    assert by_std["employees_total"].zero_yield is False
    assert any(sample[0] == "company_guidance" and sample[-1] == "ZERO_YIELD_TASK" for sample in result.sample_rows)


def test_semantic_critic_respects_call_cap_and_collects_defects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm, "is_configured", lambda: True)
    monkeypatch.setattr(llm.settings, "llm_api_key", "test-key")
    monkeypatch.setattr(llm.settings, "llm_base_url", "https://example.invalid/v1")
    monkeypatch.setattr(gateway, "capacity_environment", lambda: "staging")

    conn = _FakeConn(
        {
            "zero_yield_samples": [("0000320193-26-000001", '{"prompt":"extract"}', '{"outcome":"accepted"}')],
            "guidance_samples": [
                (320193, "revenue", "5.5", "FY2025", "Fiscal 2025 revenue grew 5.5% YoY."),
                (789019, "revenue", "12.0", "FY2027", "Expect FY2027 revenue growth of 12%."),
            ],
            "card_samples": [("AAPL", "company", "model_glm", "<div>Gross profit rose 10%</div>")],
            "supply_samples": [("rel-1234567890", "TSMC fabricates Apple chips.", '{"role":"supplier"}')],
            "segment_samples": [(320193, "Services", 96000000000, 391000000000, "2025-09-27")],
        }
    )
    zero_tasks = [llm_semantic_audit.TaskYieldRow("company_guidance", 4, 4, 0, 0, 0, True)]
    responses = [
        json.dumps(
            {"verdict": "defect", "category": "zero_yield_diagnosis", "diagnosis": "Parser rejected nested range."}
        ),
        json.dumps(
            {"verdict": "defect", "category": "historical_as_forward", "diagnosis": "Quote reports past FY2025."}
        ),
        json.dumps({"verdict": "ok", "category": None, "diagnosis": "Forward target matches quote."}),
        json.dumps({"verdict": "ok", "category": None, "diagnosis": "Consistent."}),
        json.dumps({"verdict": "ok", "category": None, "diagnosis": "Consistent."}),
        json.dumps({"verdict": "ok", "category": None, "diagnosis": "Consistent."}),
    ]
    transport = _FakeTransport(responses)

    result = llm_semantic_audit.run_semantic_critic(
        conn,
        zero_tasks,
        now=datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
        max_calls=15,
        transport=transport,
    )
    # First item is zero_yield but critic verdict is "defect"; add a second ok zero_yield check below.
    assert result.invariant_id == "llm-semantic-critic"
    assert result.kind == "fact"
    assert result.population <= 15
    assert result.violation_count == 2
    assert len(transport.calls) == result.population


def test_semantic_critic_queries_card_json_and_does_not_force_zero_yield_ok_as_defect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(llm, "is_configured", lambda: True)
    monkeypatch.setattr(llm.settings, "llm_api_key", "test-key")
    monkeypatch.setattr(llm.settings, "llm_base_url", "https://example.invalid/v1")
    monkeypatch.setattr(gateway, "capacity_environment", lambda: "staging")

    seen_sql: list[str] = []

    class _SqlConn(_FakeConn):
        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _FakeConn:
            seen_sql.append(" ".join(sql.split()))
            return super().execute(sql, params)

    conn = _SqlConn(
        {
            "zero_yield_samples": [("0000320193-26-000001", '{"prompt":"extract"}', '{"outcome":"accepted"}')],
            "card_samples": [("AAPL", "company", "model_glm", '{"headline":"Gross profit up"}')],
        }
    )
    zero_tasks = [llm_semantic_audit.TaskYieldRow("company_guidance", 4, 4, 0, 0, 0, True)]
    transport = _FakeTransport(
        [
            json.dumps({"verdict": "ok", "category": None, "diagnosis": "Intentional refusal on partial text."}),
            json.dumps({"verdict": "ok", "category": None, "diagnosis": "Consistent card JSON."}),
        ]
    )
    result = llm_semantic_audit.run_semantic_critic(
        conn,
        zero_tasks,
        now=datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
        max_calls=15,
        transport=transport,
    )
    assert result.violation_count == 0
    assert any("card_json::text" in stmt for stmt in seen_sql)
    assert not any("left(html" in stmt for stmt in seen_sql)


def test_run_non_blocking_persists_fact_and_verdict_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted: list[output_invariants.InvariantResult] = []
    verdicts: list[dict[str, Any]] = []

    monkeypatch.setattr(llm, "is_configured", lambda: False)
    monkeypatch.setattr(
        output_invariants,
        "persist_results",
        lambda conn, results, **kw: persisted.extend(results),
    )
    monkeypatch.setattr(
        llm_semantic_audit.nightly_verdicts,
        "record",
        lambda name, **kw: verdicts.append({"name": name, **kw}),
    )

    conn = _FakeConn(
        {
            "yield_rows": [("company_guidance", 4, 0, 4, 0)],
            "persisted_guidance": 0,
        }
    )
    results = llm_semantic_audit.run_non_blocking(dagster_run_id="run-123", connection=conn)
    assert len(results) == 2
    assert all(r.kind == "fact" for r in results)
    assert len(persisted) == 2
    assert verdicts and verdicts[0]["name"] == "llm_semantic_audit" and verdicts[0]["ok"] is True

    # Simulate unexpected failure -> strictly non-blocking
    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("transient fault")

    monkeypatch.setattr(llm_semantic_audit, "collect_task_yield", _boom)
    assert llm_semantic_audit.run_non_blocking(dagster_run_id="run-124", connection=conn) == []
