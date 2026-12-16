"""Data-quality checks against environment database (#674, #725, #581)."""

import contextlib
import inspect
import io
import json
import time
from collections import deque
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import dagster as dg
import psycopg
from dagster._core.launcher import WorkerStatus
from truealpha_contracts.environment_contract import load_environment_contract
from truealpha_contracts.universes import key_of_lane, lane_name, record, served_keys, universes_with_role

from data_engine import db
from data_engine.config import settings
from data_engine.datahub.oracle_outcomes import (
    count_magnitude_disagreements,
    load_oracle_outcomes_rollup,
    record_oracle_outcomes_safely,
    wilson_breached_comparators,
)
from data_engine.datahub.question_coverage import NO_HEAD_SUMMARY, declared_environment
from data_engine.environment_universes import (
    any_environment_universe_names,
    contract_schedule_status,
    scheduled_universe_names,
)
from data_engine.external_op import external_op
from data_engine.lanes.capture import TICKS
from data_engine.lanes.standards import HEAD_REPORTS_JOB_NAME, run_universe
from data_engine.quality import job_run_health, llm_semantic_audit, output_invariants, surface_proof, topt_baseline
from data_engine.quality.nightly_verdicts import (
    TICK_TAG,
    check_name,
    newest_is_red,
    tick_from_config,
    tick_of,
    verdict,
)
from data_engine.run_launcher import WAITS_FOR_RUNS_TAG
from data_engine.sources import gateway

OUTPUT_INVARIANTS_JOB_NAME = "output_invariants_check"
OUTPUT_INVARIANTS_CRON = load_environment_contract().lane_cron("output_invariants_schedule")
SURFACE_SETTLE_TIMEOUT = timedelta(minutes=15)
SURFACE_SETTLE_POLL_SECONDS = 60.0
HEAD_REPORTS_GRACE = timedelta(minutes=10)

CONFIDENCE_REPORT_JOB_NAME = "datahub_confidence_report"
CONFIDENCE_REPORT_CRON = load_environment_contract().lane_cron("datahub_confidence_report_schedule")

MODEL_KEY_HEALTH_JOB_NAME = "model_key_health"


def model_key_health_cron(environment: str) -> str:
    return load_environment_contract().model_seat.probe_cron(environment)


JOB_RUN_HEALTH_JOB_NAME = "job_run_health_check"
JOB_RUN_HEALTH_CRON = load_environment_contract().lane_cron("job_run_health_schedule")

TOPT_BASELINE_JOB_NAME = "topt_baseline_check"
TOPT_BASELINE_CRON = load_environment_contract().lane_cron("topt_baseline_schedule")

OUTPUT_INVARIANTS_VERDICT = "output_invariants"
REPORT_SURFACE_VERDICT = "report_surface_proof"
CONFIDENCE_REPORT_VERDICT = "datahub_confidence_report"
MODEL_KEY_HEALTH_VERDICT = "model_key_health"
JOB_RUN_HEALTH_VERDICT = "job_run_health"
TOPT_BASELINE_VERDICT = "topt_baseline"
LLM_SEMANTIC_AUDIT_VERDICT = llm_semantic_audit.VERDICT_NAME
NIGHTLY_VERDICTS: tuple[str, ...] = (
    OUTPUT_INVARIANTS_VERDICT,
    REPORT_SURFACE_VERDICT,
    *(check_name(CONFIDENCE_REPORT_VERDICT, universe) for universe in any_environment_universe_names()),
    MODEL_KEY_HEALTH_VERDICT,
    JOB_RUN_HEALTH_VERDICT,
    TOPT_BASELINE_VERDICT,
    LLM_SEMANTIC_AUDIT_VERDICT,
)


def _op_verdict(context: dg.OpExecutionContext, name: str, *, tick: datetime | None = None):
    return verdict(name, registered=NIGHTLY_VERDICTS, run_id=context.run_id, tick=tick or tick_of(context))


@external_op
def run_output_invariants(context: dg.OpExecutionContext) -> str:
    with _op_verdict(context, OUTPUT_INVARIANTS_VERDICT) as outcome:
        _await_settled(context)
        report = io.StringIO()
        with contextlib.redirect_stdout(report), contextlib.redirect_stderr(report):
            exit_code = output_invariants.main(
                [
                    "--database-url",
                    settings.database_url,
                    "--require-coverage",
                    "--persist",
                    "--dagster-run-id",
                    context.run_id,
                ]
            )
        lines = report.getvalue().splitlines()
        for line in lines:
            context.log.info(line)
        outcome.summary = invariants_summary(lines, exit_code)
        outcome.failed = exit_code != 0
        if outcome.failed:
            context.log.warning("output invariants: exit %s — recorded critical failure (#1647, #2010)", exit_code)
    with _op_verdict(context, LLM_SEMANTIC_AUDIT_VERDICT) as audit_outcome:
        try:
            audit_results = llm_semantic_audit.run_non_blocking(dagster_run_id=context.run_id, record_verdict=False)
            if len(audit_results) == 2:
                yield_res, critic_res = audit_results
                audit_outcome.summary = (
                    f"tasks={yield_res.population} zero_yield={yield_res.violation_count} "
                    f"critic_sampled={critic_res.population} critic_flagged={critic_res.violation_count}"
                )
            else:
                audit_outcome.summary = "llm_semantic_audit skipped or empty (non-blocking)"
        except Exception as exc:  # noqa: BLE001
            context.log.warning("llm semantic audit failed non-blockingly: %s", exc)
            audit_outcome.summary = f"non-blocking skip: {type(exc).__name__}"
    return report.getvalue()


def invariants_summary(lines: list[str], exit_code: int) -> str:
    marks = [parts[0] for line in lines if line.startswith("  ") and (parts := line.split())]
    fact_count = marks.count("FACT")
    fact_part = f", {fact_count} fact" if fact_count > 0 else ""
    counts = f"{marks.count('ok')} held{fact_part}, {marks.count('EMPTY')} empty"
    if exit_code == 0:
        return counts
    failed = [
        line.removeprefix("invariant failed: ").split(":", 1)[0]
        for line in lines
        if line.startswith("invariant failed: ")
    ]
    return f"exit {exit_code}: {len(failed)} failed ({', '.join(failed) or 'none named, see the run log'}); {counts}"


UNFINISHED_RUN_STATUSES = (
    dg.DagsterRunStatus.QUEUED,
    dg.DagsterRunStatus.NOT_STARTED,
    dg.DagsterRunStatus.STARTING,
    dg.DagsterRunStatus.STARTED,
    dg.DagsterRunStatus.CANCELING,
)
_ORPHAN_CHECK_STATUSES = frozenset({dg.DagsterRunStatus.STARTED, dg.DagsterRunStatus.STARTING})
IN_FLIGHT_MAX_AGE = timedelta(hours=12)
ORPHAN_RUN_MAX_AGE = timedelta(hours=3)
_SETTLED_OUTPUT_INVARIANTS_RUNS: deque[str] = deque(maxlen=64)


def _normalize_lane(raw: str) -> str:
    try:
        return lane_name(key_of_lane(raw))
    except Exception:  # noqa: BLE001
        pass
    try:
        return lane_name(raw)
    except Exception:  # noqa: BLE001
        return raw


def _run_timestamp(record_obj: Any) -> datetime | None:
    if (start := getattr(record_obj, "start_time", None)) is not None:
        return datetime.fromtimestamp(float(start), UTC)
    if (created := getattr(record_obj, "create_timestamp", None)) is not None:
        return created if created.tzinfo is not None else created.replace(tzinfo=UTC)
    return None


def _is_orphaned_run(
    instance: dg.DagsterInstance,
    run: dg.DagsterRun,
    *,
    now: datetime,
    started_at: datetime | None = None,
) -> bool:
    if run.status not in _ORPHAN_CHECK_STATUSES:
        return False
    if started_at is not None and now - started_at > ORPHAN_RUN_MAX_AGE:
        return True
    run_launcher = getattr(instance, "run_launcher", None)
    if run_launcher is not None and getattr(run_launcher, "supports_check_run_worker_health", False):
        try:
            if run_launcher.check_run_worker_health(run).status == WorkerStatus.FAILED:
                return True
        except Exception:  # noqa: BLE001
            return False
    return False


def runs_in_flight(
    instance: dg.DagsterInstance,
    *,
    now: datetime | None = None,
    universe: str | None = None,
    exclude_run_id: str | None = None,
) -> dict[str, str]:
    check_now = now or datetime.now(UTC)
    created_after = check_now - IN_FLIGHT_MAX_AGE
    statuses = list(UNFINISHED_RUN_STATUSES)
    served = {lane_name(key) for key in served_keys()}
    ticks = {tick.job_name: tick.lane_name for tick in TICKS if tick.lane_name in served}
    target_lane = _normalize_lane(universe) if universe else None
    found: dict[str, str] = {}
    for job_name in (*ticks, HEAD_REPORTS_JOB_NAME):
        flt = dg.RunsFilter(job_name=job_name, statuses=statuses, created_after=created_after)
        items = (
            [(rec.dagster_run, _run_timestamp(rec)) for rec in instance.get_run_records(filters=flt)]
            if hasattr(instance, "get_run_records")
            else [(run, None) for run in instance.get_runs(filters=flt)]
        )
        for run, started_at in items:
            if exclude_run_id and run.run_id == exclude_run_id:
                continue
            if _is_orphaned_run(instance, run, now=check_now, started_at=started_at):
                continue
            raw_universe = ticks.get(job_name) or run_universe(run.run_config or {})
            run_lane = _normalize_lane(raw_universe)
            if target_lane is not None and run_lane != target_lane:
                continue
            if run_lane in served:
                found.setdefault(
                    run_lane, f"{job_name} run {run.run_id[:8]} is {run.status.value.lower().replace('_', ' ')}"
                )
    return found


def settling(
    connection: psycopg.Connection,
    instance: dg.DagsterInstance,
    *,
    now: datetime,
    universe: str | None = None,
    exclude_run_id: str | None = None,
) -> dict[str, str]:
    target_lane = _normalize_lane(universe) if universe else None
    missing_reports = surface_proof.fresh_heads_without_reports(connection, now=now, grace=HEAD_REPORTS_GRACE)
    if target_lane is not None:
        missing_reports = {k: v for k, v in missing_reports.items() if k == target_lane}
    return {
        **missing_reports,
        **runs_in_flight(instance, now=now, universe=target_lane, exclude_run_id=exclude_run_id),
    }


_sleep = time.sleep


def _context_job_name(context: Any) -> str | None:
    try:
        name = getattr(context, "job_name", None)
    except Exception:  # noqa: BLE001 — DirectOpExecutionContext raises DagsterInvalidPropertyError
        return None
    return name if isinstance(name, str) else None


def _context_run_id(context: Any) -> str | None:
    try:
        rid = getattr(context, "run_id", None)
    except Exception:  # noqa: BLE001
        return None
    return rid if isinstance(rid, str) and rid else None


def _call_settling(
    connection: psycopg.Connection,
    instance: dg.DagsterInstance,
    *,
    now: datetime,
    universe: str | None,
    exclude_run_id: str | None,
) -> dict[str, str]:
    params = inspect.signature(settling).parameters
    accepts_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    if accepts_kw or ("universe" in params and "exclude_run_id" in params):
        return settling(connection, instance, now=now, universe=universe, exclude_run_id=exclude_run_id)
    pending = settling(connection, instance, now=now)
    return {k: v for k, v in pending.items() if k == universe} if universe is not None else pending


def _await_settled(context: dg.OpExecutionContext, *, universe: str | None = None) -> None:
    target_lane = _normalize_lane(universe) if universe else None
    run_id = _context_run_id(context)
    job_name = _context_job_name(context)
    if target_lane is None and job_name == OUTPUT_INVARIANTS_JOB_NAME and run_id is not None:
        if run_id in _SETTLED_OUTPUT_INVARIANTS_RUNS:
            context.log.info(f"skipping duplicate settle wait for {job_name} run {run_id[:8]}")
            return
    deadline = time.monotonic() + min(SURFACE_SETTLE_TIMEOUT.total_seconds(), 900.0)
    try:
        while True:
            try:
                with db.connect() as connection:
                    pending = _call_settling(
                        connection,
                        context.instance,
                        now=datetime.now(UTC),
                        universe=target_lane,
                        exclude_run_id=run_id,
                    )
            except psycopg.Error as exc:
                context.log.warning(
                    f"transient database error while waiting to settle ({type(exc).__name__}); retrying"
                )
                if time.monotonic() >= deadline:
                    return
                _sleep(SURFACE_SETTLE_POLL_SECONDS)
                continue
            if not pending:
                return
            described = "; ".join(f"{u}: {why}" for u, why in sorted(pending.items()))
            if time.monotonic() >= deadline:
                context.log.warning(f"still settling after {SURFACE_SETTLE_TIMEOUT}: {described}")
                return
            context.log.info(f"waiting for {described}")
            _sleep(SURFACE_SETTLE_POLL_SECONDS)
    finally:
        if target_lane is None and job_name == OUTPUT_INVARIANTS_JOB_NAME and run_id is not None:
            _SETTLED_OUTPUT_INVARIANTS_RUNS.append(run_id)


NO_SCHEDULED_HEAD = "no scheduled governed head"


def stale_served_heads(
    connection: psycopg.Connection,
    *,
    universe_prefix: str = "",
    environment: str | None = None,
    require_head: bool = False,
) -> list[str]:
    if environment is None:
        try:
            environment = declared_environment(connection)
        except Exception:  # noqa: BLE001
            environment = settings.environment
    out: list[str] = []
    scheduled = 0
    contract = load_environment_contract()
    rows = connection.execute(
        "select universe_id, freshness, availability, staleness_reason from mart.served_head order by universe_id"
    ).fetchall()
    for universe_id, freshness, availability, *rest in rows:
        uid = str(universe_id)
        if (universe_prefix and not uid.startswith(universe_prefix)) or not contract.is_head_scheduled(
            uid, environment
        ):
            continue
        scheduled += 1
        if str(freshness) == "fresh" and str(availability) == "available":
            continue
        reason = f" ({rest[0]})" if rest and rest[0] else ""
        out.append(f"{uid} freshness={freshness} availability={availability}{reason}")
    if require_head and not scheduled:
        out.append(f"{NO_SCHEDULED_HEAD} in {environment}: freshness is not proven (#28 V3)")
    return out


@external_op
def run_report_surface_proof(context: dg.OpExecutionContext) -> str:
    from data_engine.quality.surface_proof import prove, summary_lines, verdict_counts

    with _op_verdict(context, REPORT_SURFACE_VERDICT) as outcome:
        _await_settled(context)
        with db.connect() as connection:
            connection.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            connection.read_only = True
            now = datetime.now(UTC)
            surfaces = prove(connection, executed_at=now, settling=settling(connection, context.instance, now=now))
            stale_heads = stale_served_heads(connection, require_head=True)
        for line in summary_lines(surfaces):
            context.log.info(line)
        failed = [surface for surface in surfaces if surface.mismatched]
        settling_surfaces = [surface for surface in surfaces if surface.state == "IN-PROGRESS"]
        context.add_output_metadata(
            {
                "status": "pass" if not failed and not stale_heads else "fail",
                "surfaces": len(surfaces),
                "mismatched": len(failed),
                "in_progress": len(settling_surfaces),
            }
        )
        extras = (
            ("in progress", [s.surface for s in settling_surfaces]),
            ("mismatched", [s.surface for s in failed]),
            ("stale served_head", stale_heads),
        )
        outcome.summary = "; ".join(
            [verdict_counts(surfaces).split(";", 1)[0], *(f"{k}: {', '.join(v)}" for k, v in extras if v)]
        )
        is_red = bool(failed or stale_heads)
        outcome.failed = is_red
        if is_red:
            reasons = [surface.line for surface in failed] + [f"mart.served_head {item}" for item in stale_heads]
            context.log.warning("report surface proof recorded red verdict: %s", "; ".join(reasons))
    return json.dumps({"status": "fail" if is_red else "pass", "surfaces": [surface.line for surface in surfaces]})


@dg.job(name=OUTPUT_INVARIANTS_JOB_NAME, tags={WAITS_FOR_RUNS_TAG: "true"})
def output_invariants_job() -> None:
    run_output_invariants()
    run_report_surface_proof()


def _tick_schedule(
    name: str,
    job: dg.JobDefinition,
    cron_schedule: str,
    *,
    environment: str = settings.environment,
) -> dg.ScheduleDefinition:
    @dg.schedule(
        name=name,
        job=job,
        cron_schedule=cron_schedule,
        execution_timezone="UTC",
        default_status=contract_schedule_status(environment),
    )
    def _schedule(context: dg.ScheduleEvaluationContext) -> dg.RunRequest:
        tick = context.scheduled_execution_time.isoformat()
        return dg.RunRequest(run_key=tick, tags={TICK_TAG: tick})

    return _schedule


output_invariants_schedule = _tick_schedule("output_invariants_schedule", output_invariants_job, OUTPUT_INVARIANTS_CRON)


class ConfidenceReportConfig(dg.Config):
    executed_at: str
    universe: str = lane_name(universes_with_role("fund_consolidation")[0])


def _oracle_comparators_raw(connection: Any, report: Mapping[str, Any]) -> Mapping[str, Any]:
    raw_comparators = report.get("comparators")
    if raw_comparators is None:
        rollup = report.get("oracle_outcomes_rollup") or report.get("oracle_outcomes")
        if isinstance(rollup, Mapping) and "comparators" in rollup:
            raw_comparators = rollup["comparators"]
    if raw_comparators is None:
        raw_comparators = load_oracle_outcomes_rollup(connection, run_id=str(report["run_id"]))["comparators"]
    return raw_comparators if isinstance(raw_comparators, Mapping) else {}


def _oracle_comparators_of(
    connection: Any, report: Mapping[str, Any], *, raw: Mapping[str, Any] | None = None
) -> dict[str, int]:
    raw_comparators = _oracle_comparators_raw(connection, report) if raw is None else raw
    return {
        str(name): int(item.get("compared", 0) if isinstance(item, Mapping) else item)
        for name, item in raw_comparators.items()
    }


@external_op
def run_confidence_report(context: dg.OpExecutionContext, config: ConfidenceReportConfig) -> str:
    from data_engine.datahub.confidence_report import compile_report, persist, summary_line

    executed_at = datetime.fromisoformat(config.executed_at)
    with _op_verdict(
        context, check_name(CONFIDENCE_REPORT_VERDICT, config.universe), tick=tick_from_config(config.executed_at)
    ) as outcome:
        _await_settled(context, universe=_normalize_lane(config.universe))
        with db.connect() as connection:
            stale_heads = stale_served_heads(connection, universe_prefix=record(key_of_lane(config.universe)).id_prefix)
            if stale_heads:
                outcome.summary = f"stale served_head: {', '.join(stale_heads)}"
                outcome.failed = True
                context.log.warning("datahub confidence report recorded stale verdict: %s", outcome.summary)
                return json.dumps({"universe": config.universe, "status": "fail", "summary": outcome.summary})
            report = compile_report(connection, universe=config.universe, executed_at=executed_at)
            if report is None:
                context.log.warning("no governed head for %s; no confidence report", config.universe)
                outcome.pending = True
                outcome.summary = NO_HEAD_SUMMARY
                return json.dumps({"universe": config.universe, "report": None})
            report_id = persist(connection, report)
            connection.commit()
            oracle_rows = record_oracle_outcomes_safely(
                connection, report["run_id"], compared_at=executed_at, log=context.log
            )
            raw_comparators = _oracle_comparators_raw(connection, report)
            comparators = _oracle_comparators_of(connection, report, raw=raw_comparators)
            magnitude_breaches = count_magnitude_disagreements(connection, run_id=str(report["run_id"]))
            wilson_breaches = wilson_breached_comparators(raw_comparators)
            if not comparators:
                outcome.pending = True
                outcome.summary = f"no comparator for {report['universe_id']}"
            elif zero_comparators := sorted(name for name, count in comparators.items() if count <= 0):
                outcome.summary = (
                    f"comparator {', '.join(zero_comparators)} compared 0 rows for {report['universe_id']}"
                )
                outcome.failed = True
                context.log.warning("datahub confidence report recorded zero-comparator verdict: %s", outcome.summary)
            elif magnitude_breaches > 0 or wilson_breaches:
                reasons = [
                    *(
                        [f"{magnitude_breaches} Oracle magnitude breach(es) outside [0.67, 1.5]"]
                        if magnitude_breaches > 0
                        else []
                    ),
                    *([f"Wilson 95% ceiling breached on {', '.join(wilson_breaches)}"] if wilson_breaches else []),
                ]
                outcome.summary = f"{'; '.join(reasons)} for {report['universe_id']}"
                outcome.failed = True
                context.log.warning("datahub confidence report failed Oracle quality gate: %s", outcome.summary)
            else:
                outcome.summary = f"report persisted for {report['universe_id']}"
        verdict_status = "fail" if outcome.failed else "pass"
    summary = summary_line(report)
    context.log.info("confidence report %s: %s", report_id, summary)
    context.add_output_metadata(
        {
            "status": verdict_status,
            "report_id": report_id,
            "universe_id": report["universe_id"],
            "run_id": report["run_id"],
            "sources_connected": ", ".join(report["sources_connected"]),
            **{f"{name}_mean_confidence": family["mean_confidence"] for name, family in report["families"].items()},
            "close_agreement_rate": str(report["accuracy"]["close"]["agreement_rate"]),
            "oracle_outcomes_written": oracle_rows is not None,
            "oracle_outcomes_rows": oracle_rows or 0,
        }
    )
    return json.dumps({"status": verdict_status, "report_id": report_id, "summary": summary})


@dg.job(name=CONFIDENCE_REPORT_JOB_NAME, tags={WAITS_FOR_RUNS_TAG: "true"})
def datahub_confidence_report_job() -> None:
    run_confidence_report()


def _build_confidence_report_schedule(environment: str = settings.environment) -> dg.ScheduleDefinition:
    @dg.schedule(
        name="datahub_confidence_report_schedule",
        job=datahub_confidence_report_job,
        cron_schedule=CONFIDENCE_REPORT_CRON,
        execution_timezone="UTC",
        default_status=contract_schedule_status(environment),
    )
    def datahub_confidence_report_schedule(context: dg.ScheduleEvaluationContext):
        t = context.scheduled_execution_time.isoformat()
        return [
            dg.RunRequest(
                run_key=f"{t}:{u}",
                run_config=dg.RunConfig(
                    ops={"run_confidence_report": ConfidenceReportConfig(executed_at=t, universe=u)}
                ),
            )
            for u in scheduled_universe_names(environment)
        ]

    return datahub_confidence_report_schedule


datahub_confidence_report_schedule = _build_confidence_report_schedule(settings.environment)


@external_op
def run_model_key_health(context: dg.OpExecutionContext) -> str:
    from data_engine.quality.model_key_health import probe

    with _op_verdict(context, MODEL_KEY_HEALTH_VERDICT) as outcome:
        health = probe()
        outcome.summary = health.summary
        context.log.info("model key health: %s", health.summary)
        context.add_output_metadata({"outcome": health.outcome, "status_code": health.status_code or 0})
        if health.ok is None:
            outcome.pending = True
            context.log.info("model key health pending: %s", health.summary)
        elif not health.ok:
            outcome.failed = True
            context.log.warning("model key health: %s (#832, #876 W2)", health.summary)
    return json.dumps({"ok": health.ok, "outcome": health.outcome, "status_code": health.status_code})


@dg.job(name=MODEL_KEY_HEALTH_JOB_NAME)
def model_key_health_job() -> None:
    run_model_key_health()


def build_model_key_health_schedule(environment: str) -> dg.ScheduleDefinition:
    return _tick_schedule(
        "model_key_health_schedule",
        model_key_health_job,
        model_key_health_cron(environment),
        environment=environment,
    )


model_key_health_schedule = build_model_key_health_schedule(settings.environment)


def _run_dashboard_verdict(
    context: dg.OpExecutionContext,
    verdict_name: str,
    label: str,
    issue: str,
    evaluate: Callable[[psycopg.Connection, Any, datetime], tuple[str, bool, dict[str, Any], dict[str, Any]]],
) -> str:
    payload: dict[str, Any] = {}
    tick = tick_of(context)
    now = tick or datetime.now(UTC)
    with (
        _op_verdict(context, verdict_name, tick=tick) as outcome,
        db.connect(autocommit=True) as connection,
    ):
        summary, is_red, metadata, payload = evaluate(connection, outcome, now)
        context.log.info(f"{label}: {summary}")
        outcome.summary = outcome.summary or summary
        context.add_output_metadata(metadata)
        outcome.failed = is_red
        if is_red:
            context.log.warning(f"{label}: {summary} ({issue})")
    return json.dumps(payload)


def _active_dagster_job_names() -> frozenset[str]:
    from data_engine.lanes import lane_definitions

    return frozenset(job.name for defs in lane_definitions().values() for job in defs.resolve_all_job_defs())


@external_op
def run_job_run_health(context: dg.OpExecutionContext) -> str:
    def _evaluate(
        connection: psycopg.Connection, outcome: Any, now: datetime
    ) -> tuple[str, bool, dict[str, Any], dict[str, Any]]:
        judgement = job_run_health.judge(
            job_run_health.read_runs(connection, now=now),
            now=now,
            active_jobs=_active_dagster_job_names(),
        )
        if not judgement.jobs:
            outcome.pending = True
            outcome.summary = f"no finished run in {job_run_health.WINDOW_DAYS} days; nothing to judge"
        return (
            judgement.summary,
            bool(judgement.red),
            {"jobs": len(judgement.jobs), "red": len(judgement.red)},
            {"red": [job.job for job in judgement.red], "summary": judgement.summary},
        )

    return _run_dashboard_verdict(context, JOB_RUN_HEALTH_VERDICT, "job run health", "#1466", _evaluate)


@dg.job(name=JOB_RUN_HEALTH_JOB_NAME)
def job_run_health_job() -> None:
    run_job_run_health()


job_run_health_schedule = _tick_schedule("job_run_health_schedule", job_run_health_job, JOB_RUN_HEALTH_CRON)


@external_op
def run_topt_baseline(context: dg.OpExecutionContext) -> str:
    contract = load_environment_contract()
    _await_settled(context, universe="topt")

    def _evaluate(
        connection: psycopg.Connection, outcome: Any, now: datetime
    ) -> tuple[str, bool, dict[str, Any], dict[str, Any]]:
        topt_settling = surface_proof.fresh_heads_without_reports(connection, now=now, grace=HEAD_REPORTS_GRACE).get(
            "topt"
        )
        inst = getattr(context, "instance", None)
        in_flight = runs_in_flight(inst, now=now, universe="topt").get("topt") if inst is not None else None
        judgement = topt_baseline.judge(
            gppe=topt_baseline.read_q1(connection),
            quota=topt_baseline.read_quota(
                connection, now=now, environment=gateway.capacity_environment(), contract=contract
            ),
            server=topt_baseline.read_server(budget_mib=contract.code_server_capacity.server_mib),
            schema=topt_baseline.read_schema(settings.database_url),
        )
        settling_reason = topt_settling or in_flight
        if (
            not judgement.ok
            and settling_reason
            and [row.key for row in judgement.failed] == ["Q1"]
            and "no coverage report names this head" in judgement.failed[0].text
        ):
            outcome.pending = True
            pending_summary = f"pending: {settling_reason}"
            return (
                pending_summary,
                False,
                {"failed": 0, "not_measured": len(judgement.unmeasured), "pending": 1},
                {"failed": [], "pending": True, "summary": pending_summary},
            )
        return (
            judgement.summary,
            not judgement.ok,
            {"failed": len(judgement.failed), "not_measured": len(judgement.unmeasured)},
            {"failed": [row.key for row in judgement.failed], "summary": judgement.summary},
        )

    return _run_dashboard_verdict(context, TOPT_BASELINE_VERDICT, "topt baseline", "#1664", _evaluate)


@dg.job(name=TOPT_BASELINE_JOB_NAME)
def topt_baseline_job() -> None:
    run_topt_baseline()


topt_baseline_schedule = _tick_schedule("topt_baseline_schedule", topt_baseline_job, TOPT_BASELINE_CRON)


OUTPUT_INVARIANTS_SENSOR_NAME = "output_invariants_on_advance"
OUTPUT_INVARIANTS_SENSOR_INTERVAL_SECONDS = 300


@dg.sensor(
    name=OUTPUT_INVARIANTS_SENSOR_NAME,
    job=output_invariants_job,
    minimum_interval_seconds=OUTPUT_INVARIANTS_SENSOR_INTERVAL_SECONDS,
    default_status=dg.DefaultSensorStatus.RUNNING,
)
def output_invariants_on_advance_sensor(context: dg.SensorEvaluationContext):
    try:
        with db.connect() as connection:
            rows = connection.execute(
                "select universe_id, coalesce(run_id, head_run_id, '') from mart.served_head order by universe_id"
            ).fetchall()
    except psycopg.Error as exc:
        yield dg.SkipReason(f"cannot read mart.served_head: {type(exc).__name__}")
        return
    state_key = f"heads:{','.join(f'{u}={r}' for u, r in rows)}"
    if context.cursor == state_key:
        yield dg.SkipReason("already evaluated on current governed heads")
        return
    has_red = any(newest_is_red(name) for name in (OUTPUT_INVARIANTS_VERDICT, REPORT_SURFACE_VERDICT))
    context.update_cursor(state_key)
    if not has_red:
        yield dg.SkipReason("newest output_invariants and report_surface_proof verdicts are green")
        return
    tick = datetime.now(UTC).replace(microsecond=0).isoformat()
    yield dg.RunRequest(run_key=state_key, tags={TICK_TAG: tick})


def build_definitions(environment: str = settings.environment) -> dg.Definitions:
    if environment == settings.environment:
        schedules = [
            output_invariants_schedule,
            datahub_confidence_report_schedule,
            model_key_health_schedule,
            job_run_health_schedule,
            topt_baseline_schedule,
        ]
    else:
        schedules = [
            _tick_schedule(
                "output_invariants_schedule",
                output_invariants_job,
                OUTPUT_INVARIANTS_CRON,
                environment=environment,
            ),
            _build_confidence_report_schedule(environment),
            build_model_key_health_schedule(environment),
            _tick_schedule(
                "job_run_health_schedule",
                job_run_health_job,
                JOB_RUN_HEALTH_CRON,
                environment=environment,
            ),
            _tick_schedule(
                "topt_baseline_schedule",
                topt_baseline_job,
                TOPT_BASELINE_CRON,
                environment=environment,
            ),
        ]
    return dg.Definitions(
        jobs=[
            output_invariants_job,
            datahub_confidence_report_job,
            model_key_health_job,
            job_run_health_job,
            topt_baseline_job,
        ],
        schedules=schedules,
        sensors=[output_invariants_on_advance_sensor],
    )


defs = build_definitions()
