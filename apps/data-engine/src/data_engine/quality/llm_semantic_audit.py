"""Non-blocking post-execution LLM semantic auditor and task yield tracker (#2026)."""

from __future__ import annotations

import json
import logging
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from data_engine import db
from data_engine.quality import nightly_verdicts, output_invariants
from data_engine.sources import llm

logger = logging.getLogger(__name__)

VERDICT_NAME = "llm_semantic_audit"
YIELD_INVARIANT_ID = "llm-semantic-yield"
CRITIC_INVARIANT_ID = "llm-semantic-critic"

YIELD_WINDOW_DAYS = 7
ZERO_YIELD_MIN_CALLS = 3
MAX_CRITIC_CALLS_PER_RUN = 15
MAX_SAMPLES_PER_SURFACE = 3

LLM_SEMANTIC_CRITIC_INSTRUCTIONS = (
    "You audit one generated output or zero-yield task sample for semantic fidelity against its filing evidence. "
    "Flag real semantic defects only: rounding or unit magnitude mismatch, historical results mislabeled as forward "
    "guidance, partner versus competitor/customer inversion, fabricated numbers unsupported by the quote, or "
    "obvious prompt/schema breakdown causing zero persisted rows. "
    'Respond ONLY with JSON: {"verdict": "ok"|"defect", "category": "<short tag or null>", '
    '"diagnosis": "<one concise sentence>"}.'
)

LLM_SEMANTIC_CRITIC_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["ok", "defect"]},
        "category": {"type": ["string", "null"]},
        "diagnosis": {"type": "string"},
    },
    "required": ["verdict", "category", "diagnosis"],
}

LLM_SEMANTIC_CRITIC_TASK = llm.ModelTask(
    prompt_version="llm-semantic-critic:v1",
    instructions=LLM_SEMANTIC_CRITIC_INSTRUCTIONS,
    response_schema=LLM_SEMANTIC_CRITIC_SCHEMA,
    max_tokens=300,
    timeout_seconds=45,
    answer_required=False,
    wire_format="json_object",
)

# Maps LLM task standard name -> (table_name, count_sql) for persisted outputs in the audit window.
_SURFACE_PERSIST_SQL: dict[str, tuple[str, str]] = {
    "company_guidance": (
        "staging.company_guidance_facts",
        "select count(*) from staging.company_guidance_facts where recorded_at >= %s",
    ),
    "xhs_card": (
        "mart.research_card_artifacts",
        "select count(*) from mart.research_card_artifacts "
        "where recorded_at >= %s and coalesce(render_mode, '') <> 'deterministic_fallback'",
    ),
    "supply_chain": (
        "staging.entity_relations",
        "select count(*) from staging.entity_relations where relation_type = 'supplies_to' and recorded_at >= %s",
    ),
    "segment_select": (
        "staging.issuer_segment_revenue_facts",
        "select count(*) from staging.issuer_segment_revenue_facts where recorded_at >= %s",
    ),
    "segment_theme": (
        "staging.issuer_segment_revenue_facts",
        "select count(*) from staging.issuer_segment_revenue_facts where recorded_at >= %s",
    ),
}

_INVOCATION_YIELD_SQL = """
select standard,
       count(*) as calls,
       count(*) filter (where coalesce(decision->>'outcome', '') = 'accepted') as accepted,
       count(*) filter (where coalesce(decision->>'outcome', '') = 'abstained') as abstained,
       count(*) filter (where coalesce(decision->>'outcome', '') = 'invalid') as invalid
from staging.model_invocations
where started_at >= %s
  and standard <> 'llm_semantic_audit'
group by standard
order by calls desc, standard asc
"""


@dataclass(frozen=True)
class TaskYieldRow:
    standard: str
    calls: int
    accepted: int
    persisted: int
    abstained: int
    invalid: int
    zero_yield: bool

    @property
    def yield_rate(self) -> float:
        return round(self.persisted / self.calls, 4) if self.calls > 0 else 0.0

    @property
    def abstained_rate(self) -> float:
        return round(self.abstained / self.calls, 4) if self.calls > 0 else 0.0

    @property
    def invalid_rate(self) -> float:
        return round(self.invalid / self.calls, 4) if self.calls > 0 else 0.0


def _table_exists(connection: Any, qualified_name: str) -> bool:
    row = connection.execute("select to_regclass(%s) is not null", (qualified_name,)).fetchone()
    return bool(row and row[0])


def collect_task_yield(
    connection: Any,
    *,
    now: datetime | None = None,
    window_days: int = YIELD_WINDOW_DAYS,
    min_zero_yield_calls: int = ZERO_YIELD_MIN_CALLS,
) -> tuple[output_invariants.InvariantResult, list[TaskYieldRow]]:
    """Compute deterministic 7-day per-task yield metrics and ZERO_YIELD_TASK flags."""
    if not _table_exists(connection, "staging.model_invocations"):
        return output_invariants.InvariantResult(YIELD_INVARIANT_ID, "fact", 0, 0, deferred=False), []

    cutoff = (now or datetime.now(UTC)) - timedelta(days=window_days)
    raw_rows = connection.execute(_INVOCATION_YIELD_SQL, (cutoff,)).fetchall()
    persisted_cache: dict[str, int] = {}
    stats: list[TaskYieldRow] = []
    samples: list[list[str]] = []
    zero_yield_count = 0

    for row in raw_rows:
        standard = str(row[0])
        calls, accepted, abstained, invalid = int(row[1]), int(row[2]), int(row[3]), int(row[4])
        if standard in _SURFACE_PERSIST_SQL:
            table_name, count_sql = _SURFACE_PERSIST_SQL[standard]
            if table_name not in persisted_cache:
                persisted_cache[table_name] = (
                    int(connection.execute(count_sql, (cutoff,)).fetchone()[0])
                    if _table_exists(connection, table_name)
                    else 0
                )
            persisted = persisted_cache[table_name]
        else:
            persisted = accepted

        zero_yield = calls >= min_zero_yield_calls and persisted == 0
        if zero_yield:
            zero_yield_count += 1
        item = TaskYieldRow(
            standard=standard,
            calls=calls,
            accepted=accepted,
            persisted=persisted,
            abstained=abstained,
            invalid=invalid,
            zero_yield=zero_yield,
        )
        stats.append(item)
        flag = "ZERO_YIELD_TASK" if zero_yield else "ok"
        samples.append(
            [
                standard,
                f"calls={calls}",
                f"persisted={persisted}",
                f"yield={item.yield_rate:.2f}",
                f"abstained={item.abstained_rate:.2f}",
                f"invalid={item.invalid_rate:.2f}",
                flag,
            ]
        )

    result = output_invariants.InvariantResult(
        invariant_id=YIELD_INVARIANT_ID,
        kind="fact",
        population=len(stats),
        violation_count=zero_yield_count,
        deferred=False,
        sample_rows=tuple(samples[:20]),
    )
    return result, stats


def _parse_critic_decision(raw_text: str) -> dict[str, Any]:
    data = json.loads(raw_text)
    if not isinstance(data, dict):
        return {"outcome": "invalid", "verdict": "ok", "category": None, "diagnosis": ""}
    verdict = str(data.get("verdict") or "ok").strip().lower()
    if verdict not in {"ok", "defect"}:
        verdict = "ok"
    return {
        "outcome": "accepted",
        "verdict": verdict,
        "category": data.get("category"),
        "diagnosis": str(data.get("diagnosis") or "").strip()[:240],
    }


def _refuse_critic(reason: str) -> dict[str, Any]:
    return {"outcome": "abstained", "verdict": "ok", "category": None, "diagnosis": reason[:240]}


def _collect_critic_candidates(
    connection: Any,
    zero_yield_tasks: list[TaskYieldRow],
    *,
    per_surface_limit: int = MAX_SAMPLES_PER_SURFACE,
) -> list[tuple[str, str, str]]:
    """Collect `(surface, label, prompt_body)` audit samples up to a bounded slice."""
    candidates: list[tuple[str, str, str]] = []

    if zero_yield_tasks and _table_exists(connection, "staging.model_invocations"):
        for task in zero_yield_tasks[:per_surface_limit]:
            rows = connection.execute(
                "select accession, left(request::text, 900), left(decision::text, 500) "
                "from staging.model_invocations where standard = %s "
                "order by started_at desc limit 1",
                (task.standard,),
            ).fetchall()
            for acc, req_txt, dec_txt in rows:
                candidates.append(
                    (
                        f"zero_yield:{task.standard}",
                        f"{task.standard}:{acc}",
                        f"Task {task.standard} had {task.calls} calls and 0 persisted rows. "
                        f"Sample request: {req_txt}\nSample decision: {dec_txt}",
                    )
                )

    if _table_exists(connection, "staging.company_guidance_facts"):
        rows = connection.execute(
            "select cik, metric_basis, growth_pct, coalesce(fiscal_period, ''), left(evidence_quote, 700) "
            "from staging.company_guidance_facts order by recorded_at desc limit %s",
            (per_surface_limit,),
        ).fetchall()
        for cik, basis, pct, fp, quote in rows:
            candidates.append(
                (
                    "company_guidance",
                    f"cik={cik}:{basis}",
                    f"Extracted guidance: metric_basis={basis}, growth_pct={pct}, fiscal_period={fp}.\nQuote: {quote}",
                )
            )

    if _table_exists(connection, "mart.research_card_artifacts"):
        rows = connection.execute(
            "select subject_key, card_kind, render_mode, left(html, 1600) "
            "from mart.research_card_artifacts "
            "where coalesce(render_mode, '') <> 'deterministic_fallback' "
            "order by recorded_at desc limit %s",
            (per_surface_limit,),
        ).fetchall()
        for subj, ckind, rmode, html in rows:
            candidates.append(
                (
                    "xhs_card",
                    f"{ckind}:{subj}",
                    f"Rendered card ({ckind}, mode={rmode}, subject={subj}):\n{html}",
                )
            )

    if _table_exists(connection, "staging.entity_relations"):
        rows = connection.execute(
            "select relation_id::text, coalesce(evidence->>'quote', ''), left(attributes::text, 600) "
            "from staging.entity_relations where relation_type = 'supplies_to' "
            "order by recorded_at desc limit %s",
            (per_surface_limit,),
        ).fetchall()
        for rel_id, quote, attrs in rows:
            candidates.append(
                (
                    "supply_chain",
                    rel_id[:12],
                    f"Extracted supplies_to edge {rel_id}: attrs={attrs}\nQuote: {quote}",
                )
            )

    if _table_exists(connection, "staging.issuer_segment_revenue_facts"):
        rows = connection.execute(
            "select cik, segment_name, segment_revenue, partition_total, period_end::text "
            "from staging.issuer_segment_revenue_facts order by recorded_at desc limit %s",
            (per_surface_limit,),
        ).fetchall()
        for cik, seg_name, seg_rev, part_total, pend in rows:
            candidates.append(
                (
                    "segment_theme",
                    f"cik={cik}:{seg_name}",
                    f"Extracted segment revenue: cik={cik}, segment={seg_name}, revenue={seg_rev}, "
                    f"partition_total={part_total}, period_end={pend}.",
                )
            )

    return candidates


def run_semantic_critic(
    connection: Any,
    zero_yield_tasks: list[TaskYieldRow],
    *,
    now: datetime | None = None,
    max_calls: int = MAX_CRITIC_CALLS_PER_RUN,
    transport: llm.Transport | None = None,
) -> output_invariants.InvariantResult:
    """Spot-check up to max_calls sampled LLM outputs; strictly non-blocking (kind='fact')."""
    budget = max(0, min(max_calls, MAX_CRITIC_CALLS_PER_RUN))
    if budget == 0 or not llm.is_configured():
        return output_invariants.InvariantResult(CRITIC_INVARIANT_ID, "fact", 0, 0, deferred=not llm.is_configured())

    candidates = _collect_critic_candidates(connection, zero_yield_tasks)[:budget]
    if not candidates:
        return output_invariants.InvariantResult(CRITIC_INVARIANT_ID, "fact", 0, 0, deferred=False)

    checked_date = (now or datetime.now(UTC)).strftime("%Y-%m-%d")
    flagged: list[list[str]] = []
    sampled = 0
    for surface, label, body in candidates:
        sampled += 1
        try:
            inv = llm.invoke(
                connection,
                task=LLM_SEMANTIC_CRITIC_TASK,
                cik=None,
                subject_key=f"audit:{surface}:{label}",
                accession=f"audit-{checked_date}",
                user_content=body,
                caller="llm_semantic_audit",
                standard="llm_semantic_audit",
                parse=_parse_critic_decision,
                refusal=_refuse_critic,
                persist=False,
                transport=transport,
            )
            decision = inv.decision
        except Exception as exc:
            logger.warning("llm_semantic_critic skipped %s (%s): %s", surface, label, exc)
            continue

        is_zero_yield = surface.startswith("zero_yield:")
        if decision.get("verdict") == "defect" or is_zero_yield:
            category = str(decision.get("category") or ("zero_yield_diagnosis" if is_zero_yield else "semantic_defect"))
            diagnosis = str(decision.get("diagnosis") or "").strip() or "flagged by semantic critic"
            flagged.append([surface, label, category, diagnosis])

    return output_invariants.InvariantResult(
        invariant_id=CRITIC_INVARIANT_ID,
        kind="fact",
        population=sampled,
        violation_count=len(flagged),
        deferred=False,
        sample_rows=tuple(flagged[:20]),
    )


def run_non_blocking(
    *,
    dagster_run_id: str,
    now: datetime | None = None,
    transport: llm.Transport | None = None,
    connection: Any | None = None,
) -> list[output_invariants.InvariantResult]:
    """Run yield + sampled critic checks, persist Fact rows, and record ok=True verdict."""
    checked_at = now or datetime.now(UTC)
    try:
        conn_ctx = nullcontext(connection) if connection is not None else db.connect(autocommit=True)
        with conn_ctx as conn:
            yield_result, stats = collect_task_yield(conn, now=checked_at)
            zero_yield_tasks = [item for item in stats if item.zero_yield]
            critic_result = run_semantic_critic(
                conn,
                zero_yield_tasks,
                now=checked_at,
                transport=transport,
            )
            results = [yield_result, critic_result]
            output_invariants.persist_results(
                conn,
                results,
                dagster_run_id=dagster_run_id,
                checked_at=checked_at,
            )
        summary = (
            f"tasks={yield_result.population} zero_yield={yield_result.violation_count} "
            f"critic_sampled={critic_result.population} critic_flagged={critic_result.violation_count}"
        )
        nightly_verdicts.record(
            VERDICT_NAME,
            ran_at=checked_at,
            ok=True,
            summary=summary,
            run_id=dagster_run_id,
        )
        return results
    except Exception as exc:
        logger.warning("llm_semantic_audit failed non-blockingly: %s", exc)
        return []
