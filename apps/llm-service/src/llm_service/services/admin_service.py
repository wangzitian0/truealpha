"""Administrator operational, DataHub, and manual pipeline trigger services."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

import psycopg
from pydantic import BaseModel, Field
from truealpha_contracts.confidence import wilson_95_upper_bound
from truealpha_contracts.confidence_bands import confidence_band, confidence_band_thresholds
from truealpha_contracts.environment_contract import UTILIZATION_CEILING, load_environment_contract
from truealpha_contracts.universes import id_prefix_like, job_name
from truealpha_runtime.backtest_trigger import enqueue_pipeline_trigger
from truealpha_runtime.checks import ObjectStorageCheck
from truealpha_runtime.research_cards import CardKind

from llm_service.config import settings
from llm_service.services._db import with_app_runtime, with_ops_reader
from llm_service.services._mart import normalize_peg_convention, normalize_ranking_universe

_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9:._-]{1,128}$")
BACKUP_RPO_HOURS = 180.0

logger = logging.getLogger(__name__)

SWEEP_RUN_SOURCE_REGEX_SOURCE = "-[0-9]{8}T[0-9]{4}$"
REGISTERED_RAW_SOURCE_FILTER = f"not (source ~ '{SWEEP_RUN_SOURCE_REGEX_SOURCE}')"
UTC_DAY_START_SQL = "(date_trunc('day', now() at time zone 'utc') at time zone 'utc')"
NON_CANARY_UNIVERSE_WHERE = "s.universe_id not like all (%s::text[])"
LEDGER_COVERAGE_DAYS = 8
_DB_HYGIENE_CACHE_TTL_SECONDS = 60.0
_DB_HYGIENE_LOCK = threading.Lock()
_DB_HYGIENE_CACHE: tuple[float, dict[str, Any]] | None = None
_DATAHUB_STATS_CACHE_TTL_SECONDS = 30.0
_DATAHUB_STATS_STALE_MAX_SECONDS = 600.0
_DATAHUB_STATS_LOCK = threading.Lock()
_DATAHUB_STATS_CACHE: tuple[float, tuple[Any, ...], DatahubStatsResponse] | None = None
_DEFAULT_WITH_OPS_READER = with_ops_reader
_DATAHUB_WATERMARK_COLS = (
    "health_max",
    "inv_max",
    "oracle_max",
    "pointer_count",
)
_DATAHUB_WATERMARK_SQL = """
select
  case when to_regclass('staging.ingestion_health_log') is not null then (select max(id) from staging.ingestion_health_log) end as health_max,
  case when to_regclass('ops.output_invariant_results') is not null then (select max(result_id) from ops.output_invariant_results) end as inv_max,
  case when to_regclass('mart.oracle_outcomes') is not null then (select max(outcome_id) from mart.oracle_outcomes) end as oracle_max,
  case when to_regclass('mart.current_pointer') is not null then (select count(*)::bigint from mart.current_pointer) end as pointer_count
"""


def _clear_db_hygiene_cache() -> None:
    """Reset the cached `db_hygiene` metrics (used in tests)."""
    global _DB_HYGIENE_CACHE
    with _DB_HYGIENE_LOCK:
        _DB_HYGIENE_CACHE = None


def _clear_datahub_stats_cache() -> None:
    """Reset the cached `get_datahub_stats` response (used in tests)."""
    global _DATAHUB_STATS_CACHE
    with _DATAHUB_STATS_LOCK:
        _DATAHUB_STATS_CACHE = None


def _aggregate_ledger_window_rows(
    rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Derive `traffic`, `usage_rows`, and `model_1302_by_day` from one 14-day `(day, source)` ledger scan."""
    traffic_acc: dict[str, dict[str, Any]] = {}
    usage_acc: dict[str, dict[str, Any]] = {}
    err_rows: list[dict[str, Any]] = []
    for r in rows:
        src = str(r["source"])
        day_str = str(r["day_str"])
        t_calls = int(r.get("today_calls") or 0)
        if t_calls > 0:
            t_entry = traffic_acc.setdefault(
                src, {"source": src, "calls": 0, "failed": 0, "_dur_sum": 0, "_dur_cnt": 0, "last_call": None}
            )
            t_entry["calls"] += t_calls
            t_entry["failed"] += int(r.get("today_failed") or 0)
            t_entry["_dur_sum"] += int(r.get("today_dur_sum") or 0)
            t_entry["_dur_cnt"] += int(r.get("today_dur_cnt") or 0)
            if (lc := r.get("today_last_call")) and (t_entry["last_call"] is None or str(lc) > t_entry["last_call"]):
                t_entry["last_call"] = str(lc)
        c7 = int(r.get("calls_7d") or 0)
        if c7 > 0:
            u = usage_acc.setdefault(
                src,
                {
                    "source": src,
                    "calls_1s": 0,
                    "calls_30s": 0,
                    "calls_60s": 0,
                    "calls_24h": 0,
                    "failed_24h": 0,
                    "rate_limited_24h": 0,
                    "calls_7d": 0,
                    "failed_7d": 0,
                },
            )
            for k in (
                "calls_1s",
                "calls_30s",
                "calls_60s",
                "calls_24h",
                "failed_24h",
                "rate_limited_24h",
                "calls_7d",
                "failed_7d",
            ):
                u[k] += int(r.get(k) or 0)
        s429 = int(r.get("status_429") or 0)
        fcalls = int(r.get("failed_calls") or 0)
        if s429 > 0 or fcalls > 0:
            err_rows.append(
                {
                    "day": day_str,
                    "source": src,
                    "status_429": s429,
                    "code_1302": int(r.get("code_1302") or 0),
                    "total_calls": int(r.get("total_calls") or 0),
                    "failed_calls": fcalls,
                }
            )
    traffic: list[dict[str, Any]] = []
    for src, acc in traffic_acc.items():
        dur_cnt = acc.pop("_dur_cnt")
        dur_sum = acc.pop("_dur_sum")
        acc["avg_ms"] = (
            int((Decimal(dur_sum) / Decimal(dur_cnt)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            if dur_cnt > 0
            else None
        )
        traffic.append(acc)
    traffic.sort(key=lambda x: (-int(x["calls"]), x["source"]))
    usage_rows = [usage_acc[k] for k in sorted(usage_acc)]
    err_rows.sort(key=lambda x: x["source"])
    err_rows.sort(key=lambda x: x["day"], reverse=True)
    return traffic, usage_rows, err_rows


def governed_latest_per_universe_sql(table: str, extra_cols: str = "", payload_expr: str = "r.payload") -> str:
    return f"""
  select h.universe_id{extra_cols},
         r.run_id as report_run_id,
         coalesce(h.run_id, h.head_run_id) as served_head_run_id,
         (h.run_id is not null and r.run_id = h.run_id) as matches_served_head,
         r.cutoff::text, r.created_at::text, {payload_expr} as payload
  from mart.served_head h
  left join lateral (
    select r.*
    from {table} r
    where r.universe_id = h.universe_id
    order by (r.run_id = coalesce(h.run_id, h.head_run_id)) desc,
             r.created_at desc
    limit 1
  ) r on true
  where h.factor_id = 'gross_profit_per_employee'
    and not starts_with(h.universe_id, 'universe:canary-')
  order by h.universe_id
"""


QUESTION_COVERAGE_SQL = governed_latest_per_universe_sql("mart.question_coverage_report")
_HIGH_CONFIDENCE_FROM, _MEDIUM_CONFIDENCE_FROM = confidence_band_thresholds()
CONFIDENCE_REPORT_SQL = """
  with latest as (
    select h.universe_id, r.run_id,
           r.run_id as report_run_id,
           coalesce(h.run_id, h.head_run_id) as served_head_run_id,
           (h.run_id is not null and r.run_id = h.run_id) as matches_served_head,
           r.cutoff::text, r.created_at::text, r.payload
    from mart.served_head h
    left join lateral (
      select r.*
      from mart.datahub_confidence_report r
      where r.universe_id = h.universe_id
      order by (r.run_id = coalesce(h.run_id, h.head_run_id)) desc,
               r.created_at desc
      limit 1
    ) r on true
    where h.factor_id = 'gross_profit_per_employee'
      and not starts_with(h.universe_id, 'universe:canary-')
    order by h.universe_id
  )
  select universe_id, run_id, report_run_id, served_head_run_id,
         matches_served_head, cutoff, created_at,
         case
           when latest.payload is null then null
           else (latest.payload - 'cells' - 'sample') || jsonb_build_object(
             'tier_counts',
             case
               when jsonb_typeof(latest.payload->'tier_counts') = 'object'
                 then latest.payload->'tier_counts'
               else coalesce((
                 select jsonb_object_agg(fam_key, counts)
                 from (
                   select fam.key as fam_key,
                     jsonb_build_object(
                       'high', count(*) filter (where tier_val = 'high' or (tier_val = '' and conf_num >= __HIGH_FROM__)),
                       'medium', count(*) filter (where tier_val = 'medium' or (tier_val = '' and conf_num >= __MEDIUM_FROM__ and conf_num < __HIGH_FROM__)),
                       'low', count(*) filter (where not coalesce(tier_val in ('high', 'medium') or (tier_val = '' and conf_num >= __MEDIUM_FROM__), false))
                     ) as counts
                   from jsonb_each(case when jsonb_typeof(latest.payload->'cells') = 'object' then latest.payload->'cells' else '{}'::jsonb end) as fam(key, value)
                   cross join lateral jsonb_each(case when jsonb_typeof(fam.value) = 'object' then fam.value else '{}'::jsonb end) as cell(key, value)
                   cross join lateral (
                     select btrim(lower(coalesce(cell.value->>'tier', ''))) as tier_val,
                            case when coalesce(cell.value->>'confidence', '') ~ '^-?[0-9]+(\\.[0-9]+)?$'
                                 then (cell.value->>'confidence')::numeric else null end as conf_num
                   ) parsed
                   group by fam.key
                 ) t
               ), '{}'::jsonb)
             end
           )
         end as payload
  from latest
""".replace("__HIGH_FROM__", str(_HIGH_CONFIDENCE_FROM)).replace("__MEDIUM_FROM__", str(_MEDIUM_CONFIDENCE_FROM))
ORACLE_OUTCOMES_SQL = """
  with served_runs as (
    select distinct h.universe_id, coalesce(h.run_id, h.head_run_id) as run_id
    from mart.served_head h
    where coalesce(h.run_id, h.head_run_id) is not null
  ),
  deduped as (
    select distinct on (
      sr.universe_id,
      o.oracle_kind,
      o.period,
      o.subject_id,
      o.field
    )
      sr.universe_id, o.field, o.result, o.reason, o.compared_at
    from served_runs sr
    join mart.oracle_outcomes o on o.run_id = sr.run_id
    order by sr.universe_id, o.oracle_kind, o.period, o.subject_id, o.field,
             o.compared_at desc, o.recorded_at desc, o.outcome_id desc
  )
  select universe_id, field,
    (count(*) filter (where result in ('agree', 'disagree')))::int as compared,
    (count(*) filter (where result = 'agree'))::int as agree,
    (count(*) filter (where result = 'disagree'))::int as disagree,
    (count(*) filter (where result = 'not_comparable'))::int as not_comparable,
    (count(*) filter (where result = 'not_comparable' and reason = 'no_served_value'))::int as no_served_value_count,
    to_char(max(compared_at) at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as newest_compared_at
  from deduped
  group by universe_id, field
  order by universe_id, field
"""

ORACLE_DISAGREEMENTS_SQL = """
  with served_runs as (
    select distinct h.universe_id, coalesce(h.run_id, h.head_run_id) as run_id
    from mart.served_head h
    where coalesce(h.run_id, h.head_run_id) is not null
  )
  select distinct on (sr.universe_id, o.oracle_kind, o.period, o.subject_id, o.field)
    sr.universe_id,
    o.subject_id,
    o.field,
    o.period,
    o.oracle_kind,
    o.source,
    o.served_value::text as served_value,
    o.oracle_value::text as oracle_value,
    o.ratio::text as ratio,
    o.tolerance::text as tolerance,
    o.reason,
    to_char(o.compared_at at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as compared_at
  from served_runs sr
  join mart.oracle_outcomes o on o.run_id = sr.run_id
  where o.result = 'disagree'
  order by sr.universe_id, o.oracle_kind, o.period, o.subject_id, o.field,
           o.compared_at desc, o.recorded_at desc, o.outcome_id desc
  limit 100
"""

SERVED_HEADS_SQL = """
  select h.environment, h.universe_id, h.universe_version, h.factor_id, h.sequence,
         h.head_run_id, h.run_id, h.artifact_key, h.family,
         sa.served_to,
         b.strategy_run_id as bound_strategy_run_id,
         h.age_hours::float as age_hours, h.limit_hours::float as limit_hours,
         h.freshness, h.availability, h.staleness_reason,
         to_char(h.advanced_at at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as advanced_at
  from mart.served_head h
  left join mart.served_artifact sa on sa.artifact_key = h.artifact_key
  left join lateral (
    select b.strategy_run_id
    from mart.strategy_run_capture_bindings b
    where b.capture_run_id = coalesce(h.run_id, h.head_run_id)
    order by b.bound_at desc, b.strategy_run_id desc
    limit 1
  ) b on true
  order by h.universe_id, h.factor_id
"""

NIGHTLY_VERDICTS_SQL = """
  select distinct on (check_name)
    check_name, ok, summary, dagster_run_id,
    to_char(ran_at at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as ran_at,
    to_char(recorded_at at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as recorded_at
  from ops.nightly_verdicts
  order by check_name, ran_at desc, recorded_at desc, verdict_id desc
"""

TRIGGER_QUEUE_SQL = """
  select request_id, job_name, requested_by, dedupe_key, force_fetch, launched_run_key,
         to_char(executed_at at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as executed_at,
         to_char(requested_at at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as requested_at,
         to_char(consumed_at at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as consumed_at
  from ops.pipeline_trigger_requests
  order by request_id desc
  limit 20
"""

ROLLBACK_QUEUE_SQL = """
  select request_id, environment, universe_id, universe_version, factor_id,
         target_run_id, reason, requested_by, dedupe_key, result_pointer_id,
         to_char(requested_at at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as requested_at,
         to_char(consumed_at at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as consumed_at
  from ops.head_rollback_requests
  order by request_id desc
  limit 20
"""

FAILED_JOB_ERRORS_SQL = """
  with recent_failures as (
    (select id, run_id, event, timestamp from dagster.event_logs
     where dagster_event_type = 'STEP_FAILURE'
       and timestamp >= (now() at time zone 'utc') - interval '7 days'
     order by id desc limit 60)
    union all
    (select id, run_id, event, timestamp from dagster.event_logs
     where dagster_event_type = 'PIPELINE_FAILURE'
       and timestamp >= (now() at time zone 'utc') - interval '7 days'
     order by id desc limit 60)
    union all
    (select id, run_id, event, timestamp from dagster.event_logs
     where dagster_event_type = 'RUN_FAILURE'
       and timestamp >= (now() at time zone 'utc') - interval '7 days'
     order by id desc limit 60)
  ),
  deduped_runs as (
    select distinct on (run_id) id, run_id, event, timestamp
    from recent_failures
    order by run_id, id desc
  ),
  top_runs as (
    select id, run_id, event, timestamp
    from deduped_runs
    order by id desc
    limit 25
  )
  select
    t.run_id,
    coalesce(r.pipeline_name, 'unknown') as job_name,
    exists (
      select 1
      from dagster.runs r2
      where r2.pipeline_name = r.pipeline_name
        and r2.status = 'SUCCESS'
        and r2.create_timestamp > r.create_timestamp
    ) as recovered,
    split_part(j.err_text, E'\\n', 1) as first_line_error,
    to_char(t.timestamp, 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as logged_at
  from top_runs t
  left join dagster.runs r on r.run_id = t.run_id
  cross join lateral (
    select coalesce(
      nullif(t.event::jsonb #>> '{dagster_event,event_specific_data,error,cause,cause,message}', ''),
      nullif(t.event::jsonb #>> '{dagster_event,event_specific_data,error,cause,message}', ''),
      nullif(t.event::jsonb #>> '{dagster_event,event_specific_data,error,message}', ''),
      nullif(t.event::jsonb #>> '{error_info,message}', ''),
      nullif(t.event::jsonb ->> 'user_message', ''),
      nullif(t.event::jsonb ->> 'message', ''),
      ''
    ) as err_text
  ) j
  where j.err_text <> ''
  order by t.id desc
  limit 20
"""

FAILED_JOB_ERRORS_EVENT_ONLY_SQL = """
  with recent_failures as (
    (select id, run_id, event, timestamp from dagster.event_logs
     where dagster_event_type = 'STEP_FAILURE'
       and timestamp >= (now() at time zone 'utc') - interval '7 days'
     order by id desc limit 60)
    union all
    (select id, run_id, event, timestamp from dagster.event_logs
     where dagster_event_type = 'PIPELINE_FAILURE'
       and timestamp >= (now() at time zone 'utc') - interval '7 days'
     order by id desc limit 60)
    union all
    (select id, run_id, event, timestamp from dagster.event_logs
     where dagster_event_type = 'RUN_FAILURE'
       and timestamp >= (now() at time zone 'utc') - interval '7 days'
     order by id desc limit 60)
  ),
  deduped_runs as (
    select distinct on (run_id) id, run_id, event, timestamp
    from recent_failures
    order by run_id, id desc
  ),
  top_runs as (
    select id, run_id, event, timestamp
    from deduped_runs
    order by id desc
    limit 25
  )
  select
    t.run_id,
    'unknown'::text as job_name,
    false as recovered,
    split_part(j.err_text, E'\\n', 1) as first_line_error,
    to_char(t.timestamp, 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as logged_at
  from top_runs t
  cross join lateral (
    select coalesce(
      nullif(t.event::jsonb #>> '{dagster_event,event_specific_data,error,cause,cause,message}', ''),
      nullif(t.event::jsonb #>> '{dagster_event,event_specific_data,error,cause,message}', ''),
      nullif(t.event::jsonb #>> '{dagster_event,event_specific_data,error,message}', ''),
      nullif(t.event::jsonb #>> '{error_info,message}', ''),
      nullif(t.event::jsonb ->> 'user_message', ''),
      nullif(t.event::jsonb ->> 'message', ''),
      ''
    ) as err_text
  ) j
  where j.err_text <> ''
  order by t.id desc
  limit 20
"""


class OpsRunRowDto(BaseModel):
    run_id: str
    job_name: str
    status: str
    created_at: str
    duration_seconds: int | None = None


class OpsDataEngineBuildDto(BaseModel):
    git_sha: str
    image_digest: str
    run_id: str
    created_at: str


def _parse_iso_utc(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(UTC) if raw.tzinfo else raw.replace(tzinfo=UTC)
    text = str(raw).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _parse_timestamp_utc(raw: Any) -> datetime | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            return datetime.fromtimestamp(float(raw), tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    return _parse_iso_utc(raw)


def _format_utc_z(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if dt is not None else None


def _read_json_file(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if path.is_symlink() and not path.exists():
        return None, "unreadable"
    if not path.exists():
        return None, "not_found"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "unreadable"
    return (payload, None) if isinstance(payload, dict) else (None, "unreadable")


def _extract_manifest_backup(data: Mapping[str, Any]) -> tuple[datetime | None, bool | None, str | None]:
    artifacts = data.get("artifacts")
    has_artifacts_list = isinstance(artifacts, list)
    matched_dts: list[datetime] = []
    if isinstance(artifacts, list):
        for item in artifacts:
            if isinstance(item, Mapping) and str(item.get("service_id") or "") == "truealpha/postgres":
                if (ts := _parse_timestamp_utc(item.get("created_at"))) is not None:
                    matched_dts.append(ts)
    last_dt = max(matched_dts) if matched_dts else None
    if last_dt is None and not has_artifacts_list:
        for key in ("verified_at", "generated_at", "completed_at", "last_backup_at"):
            if (ts := _parse_timestamp_utc(data.get(key))) is not None:
                last_dt = ts
                break
    ok_raw = data.get("ok")
    manifest_ok = ok_raw if isinstance(ok_raw, bool) else None
    if last_dt is not None:
        summary = f"manifest {data.get('environment') or 'backup'} artifact verified"
    elif has_artifacts_list:
        summary = "no truealpha/postgres artifact in backup manifest"
    else:
        summary = None
    return last_dt, manifest_ok, summary


def _extract_rehearsal_status(data: Mapping[str, Any]) -> tuple[datetime | None, bool | None, str | None]:
    ran_at = None
    for key in ("ran_at", "verified_at", "generated_at", "completed_at"):
        if (ts := _parse_timestamp_utc(data.get(key))) is not None:
            ran_at = ts
            break
    services = data.get("services")
    rehearsal_ok: bool | None = None
    service_detail = ""
    if isinstance(services, Mapping) and services:
        if isinstance(svc := services.get("truealpha/postgres"), Mapping):
            if isinstance(svc.get("ok"), bool):
                rehearsal_ok = svc["ok"]
            if svc.get("error"):
                service_detail = f" ({svc['error']})"
        else:
            service_detail = " (no truealpha/postgres entry)"
    elif isinstance(data.get("ok"), bool):
        rehearsal_ok = data["ok"]
    sha = str(data.get("infra2_sha") or "").strip()
    sha_note = f" @ {sha[:8]}" if sha else ""
    summary = f"rehearsal {'passed' if rehearsal_ok else 'failed' if rehearsal_ok is False else 'recorded'}{sha_note}{service_detail}"
    return ran_at, rehearsal_ok, summary


def read_backup_status(
    manifest_path: str | Path | None,
    rehearsal_path: str | Path | None = None,
    *,
    now: datetime | None = None,
    rpo_hours: float = BACKUP_RPO_HOURS,
) -> dict[str, Any]:
    """Read backup manifest and restore-rehearsal status from read-only JSON files."""
    manifest_raw = str(manifest_path or "").strip()
    rehearsal_raw = str(rehearsal_path or "").strip()
    if not manifest_raw and not rehearsal_raw:
        return {
            "status": "not_configured",
            "age_hours": None,
            "last_backup_at": None,
            "last_rehearsal_at": None,
            "rehearsal_ok": None,
            "rpo_hours": rpo_hours,
            "summary": "BACKUP_MANIFEST_PATH and RESTORE_REHEARSAL_STATUS_PATH are not configured",
        }
    current = now.astimezone(UTC) if now is not None else datetime.now(UTC)
    last_backup_dt: datetime | None = None
    manifest_ok: bool | None = None
    manifest_err: str | None = None
    notes: list[str] = []
    if manifest_raw:
        m_data, m_err = _read_json_file(Path(manifest_raw))
        manifest_err = m_err
        if m_data is not None:
            last_backup_dt, manifest_ok, m_note = _extract_manifest_backup(m_data)
            if m_note:
                notes.append(m_note)
        elif m_err == "unreadable":
            notes.append("backup manifest unreadable")
        else:
            notes.append("backup manifest file not found")

    rehearsal_dt: datetime | None = None
    rehearsal_ok: bool | None = None
    rehearsal_err: str | None = None
    if rehearsal_raw:
        r_data, r_err = _read_json_file(Path(rehearsal_raw))
        rehearsal_err = r_err
        if r_data is not None:
            rehearsal_dt, rehearsal_ok, r_note = _extract_rehearsal_status(r_data)
            if r_note:
                notes.append(r_note)
        elif r_err == "unreadable":
            rehearsal_ok = False
            notes.append("restore rehearsal status unreadable")
        else:
            notes.append("restore rehearsal status not recorded yet")

    age_h = round((current - last_backup_dt).total_seconds() / 3600.0, 2) if last_backup_dt is not None else None
    rehearsal_age_h = round((current - rehearsal_dt).total_seconds() / 3600.0, 2) if rehearsal_dt is not None else None
    if manifest_err == "unreadable" or manifest_ok is False or rehearsal_ok is False or rehearsal_err == "unreadable":
        state = "failed"
    elif (age_h is not None and age_h > rpo_hours) or (rehearsal_age_h is not None and rehearsal_age_h > rpo_hours):
        state = "stale"
    elif last_backup_dt is not None:
        state = "fresh"
    else:
        state = "not_recorded"
    return {
        "status": state,
        "age_hours": age_h,
        "last_backup_at": _format_utc_z(last_backup_dt),
        "last_rehearsal_at": _format_utc_z(rehearsal_dt),
        "rehearsal_ok": rehearsal_ok,
        "rpo_hours": rpo_hours,
        "summary": "; ".join(notes) if notes else "no backup metadata recorded",
    }


def _verdict_cadence_map(contract: Any, env: str | None) -> dict[str, float]:
    verdicts_cfg = getattr(contract, "nightly_verdicts", None)
    if verdicts_cfg is None:
        return {}
    checks = verdicts_cfg.get("checks", {}) if isinstance(verdicts_cfg, dict) else verdicts_cfg.checks
    per_universe = verdicts_cfg.get("per_universe", {}) if isinstance(verdicts_cfg, dict) else verdicts_cfg.per_universe
    cadences: dict[str, float] = {
        str(name): float(meta.get("cadence_hours", 24) if isinstance(meta, dict) else meta.cadence_hours)
        for name, meta in checks.items()
    }
    scheduled_lanes = [contract.universes[k].lane_name for k in contract.scheduled_universes(env)]
    if not scheduled_lanes and not env:
        scheduled_lanes = [u.lane_name for u in contract.universes.values() if not u.is_sentinel]
    for name, meta in per_universe.items():
        cadence = float(meta.get("cadence_hours", 24) if isinstance(meta, dict) else meta.cadence_hours)
        for lane in scheduled_lanes:
            cadences[f"{name}@{lane}"] = cadence
    return cadences


def _enrich_nightly_verdicts(
    verdicts: list[dict[str, Any]],
    *,
    env: str | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    contract = load_environment_contract()
    check_now = now or datetime.now(UTC)
    cadence_by_name = _verdict_cadence_map(contract, env)
    verdicts_cfg = getattr(contract, "nightly_verdicts", None)
    all_per_universe = (
        (verdicts_cfg.get("per_universe", {}) if isinstance(verdicts_cfg, dict) else verdicts_cfg.per_universe)
        if verdicts_cfg is not None
        else {}
    )
    enriched: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in verdicts:
        item = dict(row)
        name = str(item.get("check_name") or "")
        seen.add(name)
        base_name = name.split("@", 1)[0]
        cadence_hours = cadence_by_name.get(name)
        if cadence_hours is None and "@" in name and base_name in all_per_universe:
            meta = all_per_universe[base_name]
            cadence_hours = float(meta.get("cadence_hours", 24) if isinstance(meta, dict) else meta.cadence_hours)
        max_age_hours = round(cadence_hours * 2.0, 2) if cadence_hours is not None else None
        ran_at_dt = _parse_iso_utc(item.get("ran_at"))
        delta_seconds = (check_now - ran_at_dt).total_seconds() if ran_at_dt else None
        future = delta_seconds is not None and delta_seconds < -60.0
        age_hours = round(delta_seconds / 3600.0, 2) if delta_seconds is not None else None
        ok_val = item.get("ok")
        if future:
            freshness_state = "future"
        elif age_hours is not None and max_age_hours is not None and age_hours > max_age_hours:
            freshness_state = "stale"
        elif ok_val is True:
            freshness_state = "pass"
        elif ok_val is False:
            freshness_state = "fail"
        else:
            freshness_state = "pending"
        expected = contract.expects_verdict(name, env) if name else False
        item.update(
            {
                "freshness_state": freshness_state,
                "age_hours": age_hours,
                "future": future,
                "cadence_hours": cadence_hours,
                "max_age_hours": max_age_hours,
                "expected": expected,
            }
        )
        enriched.append(item)
    for name, cadence_hours in sorted(cadence_by_name.items()):
        if name in seen or not contract.expects_verdict(name, env):
            continue
        enriched.append(
            {
                "check_name": name,
                "ok": None,
                "summary": "missing from ops.nightly_verdicts",
                "dagster_run_id": None,
                "ran_at": None,
                "recorded_at": None,
                "freshness_state": "missing",
                "age_hours": None,
                "future": False,
                "cadence_hours": cadence_hours,
                "max_age_hours": round(cadence_hours * 2.0, 2),
                "expected": True,
            }
        )
    return enriched


class OpsOverviewResponse(BaseModel):
    runs: list[OpsRunRowDto] | str = "unavailable"
    data_engine: OpsDataEngineBuildDto | None = None
    app_git_sha: str = "unknown"
    dagster_daemon: dict[str, Any] = Field(default_factory=dict)
    recent_capture_runs: list[dict[str, Any]] = Field(default_factory=list)
    served_heads: list[dict[str, Any]] = Field(default_factory=list)
    nightly_verdicts: list[dict[str, Any]] = Field(default_factory=list)
    dependencies: list[dict[str, Any]] = Field(default_factory=list)
    failed_job_errors: list[dict[str, Any]] = Field(default_factory=list)
    trigger_queue: list[dict[str, Any]] = Field(default_factory=list)
    rollback_requests: list[dict[str, Any]] = Field(default_factory=list)


class DatahubStatsResponse(BaseModel):
    sources: list[dict[str, Any]] = Field(default_factory=list)
    capture_runs: list[dict[str, Any]] = Field(default_factory=list)
    validation: list[dict[str, Any]] = Field(default_factory=list)
    capacity: list[dict[str, Any]] = Field(default_factory=list)
    model_1302_by_day: list[dict[str, Any]] = Field(default_factory=list)
    traffic: list[dict[str, Any]] = Field(default_factory=list)
    recent_calls: list[dict[str, Any]] = Field(default_factory=list)
    ledger_coverage: list[dict[str, Any]] = Field(default_factory=list)
    question_coverage: list[dict[str, Any]] = Field(default_factory=list)
    confidence: list[dict[str, Any]] = Field(default_factory=list)
    oracle_outcomes: list[dict[str, Any]] = Field(default_factory=list)
    served_heads: list[dict[str, Any]] = Field(default_factory=list)
    served_artifacts: list[dict[str, Any]] = Field(default_factory=list)
    output_invariants: list[dict[str, Any]] = Field(default_factory=list)
    output_invariant_summary: dict[str, int] = Field(default_factory=dict)
    oracle_disagreements: list[dict[str, Any]] = Field(default_factory=list)
    llm_usage: list[dict[str, Any]] = Field(default_factory=list)
    backfill_health: list[dict[str, Any]] = Field(default_factory=list)
    db_hygiene: dict[str, Any] = Field(default_factory=dict)
    backup_status: dict[str, Any] = Field(default_factory=dict)
    diff: dict[str, Any] = Field(default_factory=dict)


class AdminSettingsResponse(BaseModel):
    environment: str
    contract_version: str
    schema_version: int
    utilization_ceiling: float
    confidence_thresholds: dict[str, str] = Field(default_factory=dict)
    freshness_limits: list[dict[str, Any]] = Field(default_factory=list)
    environments: list[dict[str, Any]] = Field(default_factory=list)
    universes: list[dict[str, Any]] = Field(default_factory=list)
    vendor_accounts: list[dict[str, Any]] = Field(default_factory=list)
    code_server_capacity: dict[str, Any] = Field(default_factory=dict)
    model_seat: dict[str, Any] = Field(default_factory=dict)
    sentinels: list[dict[str, Any]] = Field(default_factory=list)
    metric_applicability: list[dict[str, Any]] = Field(default_factory=list)
    standards_plane_schedules: dict[str, Any] = Field(default_factory=dict)


class TriggerPipelineRequest(BaseModel):
    kind: Literal["capture", "card_materialization", "deepening"] | None = None
    job_name: str | None = None
    pipeline: str | None = None
    universe: str | None = None
    executed_at: str | None = None
    force_fetch: bool = False
    idempotency_key: str | None = None
    card_kind: CardKind | None = None
    subject_key: str | None = None
    convention: str | None = None
    run_id: str | None = None
    max_cells: int | None = None
    token_budget: int | None = None
    confidence_threshold: str | None = None


class TriggerPipelineResponse(BaseModel):
    request_id: int
    dedupe_key: str
    executed_at: str
    force_fetch: bool
    job_name: str
    run_key: str
    kind: Literal["capture", "card_materialization", "deepening"] = "capture"
    config: dict[str, Any] = Field(default_factory=dict)


class HeadRollbackRequest(BaseModel):
    universe_id: str = Field(min_length=1)
    universe_version: str = Field(min_length=1)
    factor_id: str = Field(default="gross_profit_per_employee", min_length=1)
    target_run_id: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    environment: str | None = None


class HeadRollbackResponse(BaseModel):
    request_id: int
    dedupe_key: str
    environment: str
    universe_id: str
    universe_version: str
    factor_id: str
    target_run_id: str
    reason: str
    requested_at: str


def _optional_rows(
    cur: Any,
    sql: str,
    params: tuple[Any, ...] = (),
    *,
    table_check: str | None = None,
    label: str | None = None,
    timings: dict[str, float] | None = None,
    degraded: list[str] | None = None,
) -> list[dict[str, Any]]:
    t0 = time.perf_counter()
    try:
        with cur.connection.transaction():
            if table_check:
                cur.execute("select to_regclass(%s) as reg", (table_check,))
                reg_row = cur.fetchone()
                if reg_row is not None and reg_row.get("reg") is None:
                    logger.warning("optional query skipped (%s): table absent", table_check)
                    return []
            if params:
                cur.execute(sql, params)
            else:
                cur.execute(sql)
            rows = [dict(r) for r in cur.fetchall()]
            if timings is not None and label:
                timings[label] = round((time.perf_counter() - t0) * 1000.0, 1)
            return rows
    except (
        psycopg.errors.UndefinedTable,
        psycopg.errors.InsufficientPrivilege,
        psycopg.errors.QueryCanceled,
    ) as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if timings is not None and label:
            timings[label] = elapsed_ms
        if degraded is not None and label and isinstance(exc, psycopg.errors.QueryCanceled):
            degraded.append(label)
        logger.warning("optional query failed (%s, %.1fms): %s", label or table_check or "query", elapsed_ms, exc)
        return []


def _ledger_source_match(
    account_name: str,
    usage_by_source: dict[str, dict[str, Any]],
    *,
    seats: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    sum_keys = (
        "calls_1s",
        "calls_30s",
        "calls_60s",
        "calls_24h",
        "failed_24h",
        "rate_limited_24h",
        "calls_7d",
        "failed_7d",
        "kline_stocks_7d",
    )
    max_keys = ("peak_1s_24h", "peak_30s_24h", "peak_60s_24h")
    matched_rows: list[dict[str, Any]] = []
    seen_sources: set[str] = set()
    for seat in seats:
        norm_seat = seat.strip().lower()
        for src, stats in usage_by_source.items():
            if src.lower() == norm_seat and src not in seen_sources:
                seen_sources.add(src)
                matched_rows.append(stats)
    if not matched_rows:
        norm = account_name.strip().lower()
        if norm in usage_by_source:
            matched_rows.append(usage_by_source[norm])
        else:
            for source, stats in usage_by_source.items():
                if norm in source.lower() or source.lower() in norm:
                    matched_rows.append(stats)
    if not matched_rows:
        return {}
    agg: dict[str, Any] = {k: sum(int(r.get(k) or 0) for r in matched_rows) for k in sum_keys}
    for k in max_keys:
        agg[k] = max(int(r.get(k) or 0) for r in matched_rows)
    return agg


def _compute_tier_counts(cells_by_family: Any) -> dict[str, dict[str, int]]:
    if not isinstance(cells_by_family, dict):
        return {}
    counts: dict[str, dict[str, int]] = {}
    for fam_name, entries in cells_by_family.items():
        if not isinstance(entries, dict):
            continue
        high = med = low = 0
        for cell in entries.values():
            if not isinstance(cell, dict):
                continue
            tier = str(cell.get("tier") or "").strip().lower()
            if tier in ("high", "medium", "low"):
                band = tier
            else:
                conf_raw = cell.get("confidence")
                try:
                    conf_dec = (
                        Decimal(str(conf_raw).strip()) if conf_raw is not None and str(conf_raw).strip() != "" else None
                    )
                except (TypeError, InvalidOperation, ValueError):
                    conf_dec = None
                band = (
                    (confidence_band(conf_dec) or "low")
                    if conf_dec is not None and Decimal(0) <= conf_dec <= Decimal(1)
                    else "low"
                )
            if band == "high":
                high += 1
            elif band == "medium":
                med += 1
            else:
                low += 1
        counts[str(fam_name)] = {"high": high, "medium": med, "low": low}
    return counts


def _summarize_confidence_row(row: dict[str, Any]) -> dict[str, Any]:
    """Strip multi-megabyte per-entity maps from confidence report rows while preserving tier counts and summaries."""
    out = dict(row)
    raw_payload = out.get("payload")
    if isinstance(raw_payload, dict):
        tier_counts = raw_payload.get("tier_counts")
        if not isinstance(tier_counts, dict) or not tier_counts:
            tier_counts = _compute_tier_counts(raw_payload.get("cells"))
        compact_payload = {k: v for k, v in raw_payload.items() if k not in ("cells", "sample")}
        if tier_counts:
            compact_payload["tier_counts"] = tier_counts
        families = compact_payload.get("families")
        accuracy = compact_payload.get("accuracy")
        sources_connected = compact_payload.get("sources_connected")
        out["payload"] = compact_payload
        out["summary"] = {
            "subjects": compact_payload.get("subjects"),
            "sources_connected": sources_connected if isinstance(sources_connected, list) else [],
            "sources_count": len(sources_connected) if isinstance(sources_connected, list) else 0,
            "families_count": len(families) if isinstance(families, dict) else 0,
            "accuracy_fields": len(accuracy) if isinstance(accuracy, dict) else 0,
            "tier_counts": tier_counts,
            "report_version": compact_payload.get("report_version"),
            "generated_at": compact_payload.get("generated_at"),
            "mean_confidence": compact_payload.get("mean_confidence"),
            "missing_report": False,
        }
    else:
        out["summary"] = {
            "subjects": 0,
            "sources_connected": [],
            "sources_count": 0,
            "families_count": 0,
            "accuracy_fields": 0,
            "tier_counts": {},
            "report_version": None,
            "generated_at": None,
            "mean_confidence": None,
            "missing_report": True,
        }
    return out


def _attach_wilson_upper_bounds(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        bound = wilson_95_upper_bound(int(item.get("disagree") or 0), int(item.get("compared") or 0))
        item["wilson_95_upper_bound"] = f"{bound:.6f}" if bound is not None else None
        out.append(item)
    return out


def _build_vendor_capacity(contract: Any, env_name: str, usage_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    usage_by_source = {str(r["source"]): r for r in usage_rows if r.get("source") is not None}
    capacity_out: list[dict[str, Any]] = []
    for name, acct in sorted(contract.vendor_accounts.accounts.items()):
        share = contract.account_share(name, env_name)
        usage = _ledger_source_match(name, usage_by_source, seats=acct.seats)
        calls_1s = int(usage.get("calls_1s") or 0)
        calls_30s = int(usage.get("calls_30s") or 0)
        calls_60s = int(usage.get("calls_60s") or 0)
        peak_1s_24h = max(calls_1s, int(usage.get("peak_1s_24h") or 0))
        peak_30s_24h = max(calls_30s, int(usage.get("peak_30s_24h") or 0))
        peak_60s_24h = max(calls_60s, int(usage.get("peak_60s_24h") or 0))
        calls_24h = int(usage.get("calls_24h") or 0)
        calls_7d = int(usage.get("calls_7d") or 0)
        kline_stocks_7d = int(usage.get("kline_stocks_7d") or 0)
        rate_limited_24h = int(usage.get("rate_limited_24h") or 0)
        for lim in share.limits:
            window = lim.window_seconds
            share_val = lim.share
            if lim.unit in ("distinct_stock", "stocks") and "kline_stocks_7d" in usage:
                observed = kline_stocks_7d
                peak_24h = kline_stocks_7d
                util = round((observed / share_val) * 100.0, 2) if share_val and share_val > 0 else None
                remaining = max(share_val - observed, 0) if share_val is not None else None
            elif window is None:
                observed = calls_24h
                peak_24h = calls_24h
                util = None
                remaining = None
            else:
                if window <= 1:
                    observed = calls_1s
                    peak_24h = peak_1s_24h
                elif window <= 30:
                    observed = calls_30s
                    peak_24h = peak_30s_24h
                elif window <= 60:
                    observed = calls_60s
                    peak_24h = peak_60s_24h
                elif window <= 86400:
                    observed = calls_24h
                    peak_24h = calls_24h
                else:
                    observed = calls_7d
                    peak_24h = calls_7d
                util = round((observed / share_val) * 100.0, 2) if share_val and share_val > 0 else None
                remaining = max(share_val - observed, 0) if share_val is not None else None
            peak_util = round((peak_24h / share_val) * 100.0, 2) if share_val and share_val > 0 else None
            capacity_out.append(
                {
                    "account": name,
                    "environment": share.environment,
                    "limit_id": lim.limit_id,
                    "unit": lim.unit,
                    "window_seconds": lim.window_seconds,
                    "share": share_val,
                    "observed_calls": observed,
                    "peak_24h_calls": peak_24h,
                    "peak_utilization_pct": peak_util,
                    "remaining_estimate": remaining,
                    "utilization_pct": util,
                    "rate_limited_24h": rate_limited_24h,
                    "kline_stocks_7d": kline_stocks_7d if name == "moomoo_opend" else None,
                }
            )
    return capacity_out


def get_ops_overview(*, database_url: str | None = None) -> OpsOverviewResponse:
    def _q(cur: Any) -> OpsOverviewResponse:
        de: OpsDataEngineBuildDto | None = None
        cur.execute(
            "select run_id, git_sha, image_digest, created_at from ops.data_engine_identity order by created_at desc limit 1"
        )
        if row := cur.fetchone():
            de = OpsDataEngineBuildDto(
                run_id=str(row["run_id"]),
                git_sha=str(row["git_sha"]),
                image_digest=str(row["image_digest"]),
                created_at=row["created_at"].isoformat(),
            )

        runs: list[OpsRunRowDto] | str = "unavailable"
        try:
            with cur.connection.transaction():
                cur.execute("select to_regclass('dagster.runs') as reg")
                dag_reg = cur.fetchone()
                if dag_reg is None or dag_reg.get("reg") is not None:
                    cur.execute(
                        "select run_id, pipeline_name, status, create_timestamp, start_time, end_time from dagster.runs order by create_timestamp desc limit 10"
                    )
                    runs = [
                        OpsRunRowDto(
                            run_id=str(r["run_id"]),
                            job_name=str(r["pipeline_name"]),
                            status=str(r["status"]),
                            created_at=r["create_timestamp"].isoformat(),
                            duration_seconds=(
                                round(float(r["end_time"]) - float(r["start_time"]))
                                if r.get("start_time") is not None and r.get("end_time") is not None
                                else None
                            ),
                        )
                        for r in cur.fetchall()
                    ]
        except (psycopg.errors.UndefinedTable, psycopg.errors.InsufficientPrivilege) as exc:
            logger.warning("dagster.runs probe unavailable: %s", exc)

        dagster_daemon: dict[str, Any] = {
            "status": "unavailable",
            "latest_heartbeat_at": None,
            "age_seconds": None,
            "daemons": [],
        }
        try:
            with cur.connection.transaction():
                cur.execute("select to_regclass('dagster.daemon_heartbeats') as reg")
                hb_reg = cur.fetchone()
                if hb_reg is None or hb_reg.get("reg") is not None:
                    cur.execute(
                        "select daemon_type, "
                        'to_char(max(timestamp), \'YYYY-MM-DD"T"HH24:MI:SS"Z"\') as last_heartbeat_at, '
                        "round(extract(epoch from ((now() at time zone 'utc') - max(timestamp))))::int as age_seconds "
                        "from dagster.daemon_heartbeats group by daemon_type order by daemon_type"
                    )
                    hb_rows = [dict(r) for r in cur.fetchall()]
                    if not hb_rows:
                        dagster_daemon["status"] = "missing"
                    else:
                        ages = [int(r["age_seconds"]) for r in hb_rows if r.get("age_seconds") is not None]
                        latest_ts = max(
                            (str(r["last_heartbeat_at"]) for r in hb_rows if r.get("last_heartbeat_at")),
                            default=None,
                        )
                        max_age = max(ages) if ages else None
                        dagster_daemon = {
                            "status": "healthy" if max_age is not None and max_age <= 180 else "stale",
                            "latest_heartbeat_at": latest_ts,
                            "age_seconds": max_age,
                            "daemons": hb_rows,
                        }
        except (psycopg.errors.UndefinedTable, psycopg.errors.InsufficientPrivilege) as exc:
            logger.warning("dagster.daemon_heartbeats probe unavailable: %s", exc)

        pg_t0 = time.perf_counter()
        cur.execute("select 1 as ok")
        pg_row = cur.fetchone()
        pg_ms = round((time.perf_counter() - pg_t0) * 1000, 2)
        deps: list[dict[str, Any]] = [
            {
                "name": "database",
                "status": "present" if pg_row is not None else "unknown",
                "elapsed_ms": pg_ms,
                "detail": "Postgres ops reader reachable" if pg_row is not None else "Probe unverified",
            }
        ]
        graph_t0 = time.perf_counter()
        cur.execute(
            "select to_regclass('staging.entities') as e, "
            "to_regclass('staging.entity_aliases') as a, "
            "to_regclass('staging.entity_relations') as r"
        )
        graph_row = cur.fetchone()
        graph_ms = round((time.perf_counter() - graph_t0) * 1000, 2)
        if graph_row is None:
            deps.append({"name": "graph_store", "status": "unknown", "elapsed_ms": graph_ms, "detail": "Not queried"})
        elif all(graph_row.get(k) is not None for k in ("e", "a", "r")):
            deps.append(
                {
                    "name": "graph_store",
                    "status": "present",
                    "elapsed_ms": graph_ms,
                    "detail": "Postgres entity graph tables present",
                }
            )
        else:
            deps.append(
                {
                    "name": "graph_store",
                    "status": "absent",
                    "elapsed_ms": graph_ms,
                    "detail": "Postgres entity graph tables missing",
                }
            )
        if pg_row is not None and (settings.s3_endpoint or "").strip():
            s3_res = ObjectStorageCheck(settings).probe()
            deps.append(
                {
                    "name": s3_res.name,
                    "status": "present" if s3_res.ok else "absent",
                    "elapsed_ms": round(s3_res.duration_ms, 2),
                    "detail": s3_res.detail,
                }
            )

        env_name = str(getattr(settings, "environment", "") or "").strip() or None
        served_heads = _optional_rows(cur, SERVED_HEADS_SQL)
        recent_capture_runs = _optional_rows(
            cur,
            """
            with ranked as (
              select universe_id, universe_version, factor_id, target_run_id, advanced_at,
                     row_number() over (partition by universe_id, target_run_id order by advanced_at desc) as rn
              from mart.current_pointer
              where environment = (select environment from mart.environment_identity limit 1)
                and not starts_with(universe_id, 'universe:canary-')
            )
            select universe_id, universe_version, factor_id, target_run_id as run_id,
                   to_char(advanced_at at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as advanced_at
            from ranked
            where rn = 1
            order by advanced_at desc
            limit 40
            """,
            table_check="mart.current_pointer",
        )
        raw_verdicts = _optional_rows(cur, NIGHTLY_VERDICTS_SQL)
        nightly_verdicts = _enrich_nightly_verdicts(raw_verdicts, env=env_name)
        failed_job_errors = _optional_rows(
            cur,
            FAILED_JOB_ERRORS_EVENT_ONLY_SQL if isinstance(runs, str) else FAILED_JOB_ERRORS_SQL,
            table_check="dagster.event_logs",
        )
        trigger_queue = _optional_rows(cur, TRIGGER_QUEUE_SQL)
        rollback_requests = _optional_rows(cur, ROLLBACK_QUEUE_SQL)

        return OpsOverviewResponse(
            runs=runs,
            data_engine=de,
            app_git_sha=settings.git_commit_sha,
            dagster_daemon=dagster_daemon,
            recent_capture_runs=recent_capture_runs,
            served_heads=served_heads,
            nightly_verdicts=nightly_verdicts,
            dependencies=deps,
            failed_job_errors=failed_job_errors,
            trigger_queue=trigger_queue,
            rollback_requests=rollback_requests,
        )

    return with_ops_reader(_q, database_url=database_url)


def _datahub_watermark(cur: Any) -> tuple[Any, ...] | None:
    try:
        with cur.connection.transaction():
            cur.execute(_DATAHUB_WATERMARK_SQL)
            row = cur.fetchone()
    except Exception:  # noqa: BLE001
        return None
    if isinstance(row, dict) and all(col in row for col in _DATAHUB_WATERMARK_COLS):
        return tuple(row[col] for col in _DATAHUB_WATERMARK_COLS)
    return None


def get_datahub_stats(*, database_url: str | None = None) -> DatahubStatsResponse:
    global _DATAHUB_STATS_CACHE
    use_cache = database_url is None and with_ops_reader is _DEFAULT_WITH_OPS_READER
    contract = load_environment_contract()
    sentinel_likes = [id_prefix_like(k) for k, u in contract.universes.items() if u.is_sentinel]
    stale_fallback: DatahubStatsResponse | None = None
    if use_cache:
        now_entry = time.monotonic()
        with _DATAHUB_STATS_LOCK:
            if (
                _DATAHUB_STATS_CACHE is not None
                and now_entry - _DATAHUB_STATS_CACHE[0] < _DATAHUB_STATS_STALE_MAX_SECONDS
            ):
                stale_fallback = _DATAHUB_STATS_CACHE[2]

    def _q(cur: Any) -> DatahubStatsResponse:
        global _DATAHUB_STATS_CACHE
        req_t0 = time.perf_counter()
        watermark = _datahub_watermark(cur) if use_cache else None
        if watermark is not None:
            now_mono = time.monotonic()
            with _DATAHUB_STATS_LOCK:
                if (
                    _DATAHUB_STATS_CACHE is not None
                    and _DATAHUB_STATS_CACHE[1] == watermark
                    and now_mono - _DATAHUB_STATS_CACHE[0] < _DATAHUB_STATS_CACHE_TTL_SECONDS
                ):
                    logger.info(
                        "datahub_stats cache=hit total_ms=%.1f",
                        (time.perf_counter() - req_t0) * 1000.0,
                    )
                    return _DATAHUB_STATS_CACHE[2]
        timings: dict[str, float] = {}
        degraded: list[str] = []
        env_rows = _optional_rows(
            cur,
            "select environment from mart.environment_identity limit 1",
            label="env_identity",
            timings=timings,
            degraded=degraded,
        )
        env_name = (
            str(env_rows[0]["environment"]) if env_rows and env_rows[0].get("environment") else settings.environment
        )
        normalized_env = contract.normalize_environment(env_name)

        sources = _optional_rows(
            cur,
            f"""
            with recursive distinct_sources as (
              (select source from raw.fetches order by source asc limit 1)
              union all
              select (
                select f.source from raw.fetches f
                where f.source > d.source
                order by f.source asc limit 1
              )
              from distinct_sources d
              where d.source is not null
            ),
            filtered_sources as (
              select source from distinct_sources
              where source is not null and {REGISTERED_RAW_SOURCE_FILTER}
            )
            select s.source,
                   agg.fetches_total,
                   agg.fetches_24h,
                   agg.last_fetch_ts::text as last_fetch
            from filtered_sources s
            cross join lateral (
              select (select count(*)::int from raw.fetches f where f.source = s.source) as fetches_total,
                     (select count(*)::int from raw.fetches f where f.source = s.source and f.recorded_at > now() - interval '24 hours') as fetches_24h,
                     (select f.recorded_at from raw.fetches f where f.source = s.source order by f.recorded_at desc limit 1) as last_fetch_ts
            ) agg
            order by agg.last_fetch_ts desc nulls last, agg.fetches_total desc
            limit 12
            """,
            label="sources",
            timings=timings,
            degraded=degraded,
        )
        if "sources" in degraded:
            sources = _optional_rows(
                cur,
                f"""
                with recursive distinct_sources as (
                  (select source from raw.fetches order by source asc limit 1)
                  union all
                  select (
                    select f.source from raw.fetches f
                    where f.source > d.source
                    order by f.source asc limit 1
                  )
                  from distinct_sources d
                  where d.source is not null
                ),
                filtered_sources as (
                  select source from distinct_sources
                  where source is not null and {REGISTERED_RAW_SOURCE_FILTER}
                )
                select s.source,
                       null::int as fetches_total,
                       (select count(*)::int from raw.fetches f where f.source = s.source and f.recorded_at > now() - interval '24 hours') as fetches_24h,
                       (select f.recorded_at from raw.fetches f where f.source = s.source order by f.recorded_at desc limit 1)::text as last_fetch
                from filtered_sources s
                order by last_fetch desc nulls last, fetches_24h desc
                limit 12
                """,
                label="sources_fast",
                timings=timings,
                degraded=degraded,
            )
        recent_status = _optional_rows(
            cur,
            "select run_id, universe_id, cutoff::text as cutoff_str, "
            "to_char(cutoff at time zone 'utc', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') as cutoff_iso, "
            "obligation_count, (success_count + unchanged_count)::int as resolved, "
            "unchanged_count::int as unchanged_count, failed_count, complete, "
            "(cutoff > now() - interval '24 hours') as in_24h "
            "from ops.capture_status where cutoff >= now() - interval '3 days' order by cutoff desc limit 40",
            label="capture_status_3d",
            timings=timings,
            degraded=degraded,
        )
        if not recent_status and "capture_status_3d" not in degraded:
            recent_status = _optional_rows(
                cur,
                "select run_id, universe_id, cutoff::text as cutoff_str, "
                "to_char(cutoff at time zone 'utc', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') as cutoff_iso, "
                "obligation_count, (success_count + unchanged_count)::int as resolved, "
                "unchanged_count::int as unchanged_count, failed_count, complete, "
                "(cutoff > now() - interval '24 hours') as in_24h "
                "from ops.capture_status where cutoff >= now() - interval '30 days' "
                "order by ops.capture_status.cutoff desc limit 12",
                label="capture_status_30d",
                timings=timings,
                degraded=degraded,
            )
        capture_runs = [
            {
                "run_id": r["run_id"],
                "universe_id": r["universe_id"],
                "cutoff": r["cutoff_str"],
                "obligations": r["obligation_count"],
                "resolved": r["resolved"],
                "failed": r["failed_count"],
                "complete": r["complete"],
            }
            for r in recent_status[:12]
        ]
        ledger_bundle = _optional_rows(
            cur,
            f"""
            with base_14d as materialized (
              select l.called_at,
                     (l.called_at at time zone 'utc')::date as day,
                     l.source,
                     l.endpoint,
                     l.ok,
                     l.status_code,
                     l.duration_ms,
                     l.error,
                     l.fetch_key,
                     l.run_key,
                     l.repeat_reason
              from staging.api_call_ledger l
              where l.called_at >= {UTC_DAY_START_SQL} - interval '13 days'
            ),
            win as (
              select 'window'::text as row_kind,
                     jsonb_build_object(
                       'day', day,
                       'day_str', to_char(day, 'YYYY-MM-DD'),
                       'source', source,
                       'total_calls', count(*)::int,
                       'failed_calls', (count(*) filter (where not ok))::int,
                       'status_429', (count(*) filter (where status_code = 429))::int,
                       'code_1302', (count(*) filter (where coalesce(error, '') ilike %s or coalesce(error, '') ilike %s))::int,
                       'today_dur_sum', coalesce(sum(duration_ms) filter (where called_at >= {UTC_DAY_START_SQL}), 0)::bigint,
                       'today_dur_cnt', (count(duration_ms) filter (where called_at >= {UTC_DAY_START_SQL}))::int,
                       'today_calls', (count(*) filter (where called_at >= {UTC_DAY_START_SQL}))::int,
                       'today_failed', (count(*) filter (where called_at >= {UTC_DAY_START_SQL} and not ok))::int,
                       'today_last_call', to_char(max(called_at) filter (where called_at >= {UTC_DAY_START_SQL}) at time zone 'utc', 'YYYY-MM-DD HH24:MI:SS"Z"'),
                       'calls_1s', (count(*) filter (where called_at > now() - interval '1 second'))::int,
                       'calls_30s', (count(*) filter (where called_at > now() - interval '30 seconds'))::int,
                       'calls_60s', (count(*) filter (where called_at > now() - interval '60 seconds'))::int,
                       'calls_24h', (count(*) filter (where called_at > now() - interval '24 hours'))::int,
                       'failed_24h', (count(*) filter (where called_at > now() - interval '24 hours' and not ok))::int,
                       'rate_limited_24h', (count(*) filter (where called_at > now() - interval '24 hours' and (status_code = 429 or coalesce(error, '') ilike %s)))::int,
                       'calls_7d', (count(*) filter (where called_at > now() - interval '7 days'))::int,
                       'failed_7d', (count(*) filter (where called_at > now() - interval '7 days' and not ok))::int
                     ) as row_data
              from base_14d
              group by day, source
            ),
            base_24h as (
              select source, called_at
              from base_14d
              where called_at > now() - interval '24 hours'
            ),
            b1 as (
              select source, max(cnt)::int as peak_1s_24h
              from (select source, date_trunc('second', called_at) as b, count(*) as cnt from base_24h group by 1, 2) s1
              group by source
            ),
            b30 as (
              select source, max(cnt)::int as peak_30s_24h
              from (
                select source, date_bin('30 seconds', called_at, '2020-01-01'::timestamptz) as b, count(*) as cnt
                from base_24h group by 1, 2
              ) s30
              group by source
            ),
            b60 as (
              select source, max(cnt)::int as peak_60s_24h
              from (select source, date_trunc('minute', called_at) as b, count(*) as cnt from base_24h group by 1, 2) s60
              group by source
            ),
            k7 as (
              select source, count(distinct fetch_key)::int as kline_stocks_7d
              from base_14d
              where called_at > now() - interval '7 days'
                and endpoint = 'request_history_kline'
                and ok
                and fetch_key is not null
              group by source
            ),
            srcs as (
              select source from b1 union select source from b30 union select source from b60 union select source from k7
            ),
            pk as (
              select 'peak'::text as row_kind,
                     jsonb_build_object(
                       'source', srcs.source,
                       'peak_1s_24h', coalesce(b1.peak_1s_24h, 0),
                       'peak_30s_24h', coalesce(b30.peak_30s_24h, 0),
                       'peak_60s_24h', coalesce(b60.peak_60s_24h, 0),
                       'kline_stocks_7d', coalesce(k7.kline_stocks_7d, 0)
                     ) as row_data
              from srcs
              left join b1 using (source)
              left join b30 using (source)
              left join b60 using (source)
              left join k7 using (source)
            ),
            cov_base as (
              select day, source, endpoint, ok, fetch_key, run_key, repeat_reason
              from base_14d
              where called_at >= {UTC_DAY_START_SQL} - (%s::int - 1) * interval '1 day'
            ),
            per_reason as (
              select day, source, endpoint, jsonb_object_agg(repeat_reason, rows) as by_reason
              from (
                select day, source, endpoint, repeat_reason, count(*)::int as rows
                from cov_base
                where repeat_reason is not null
                group by 1, 2, 3, 4
              ) reasons
              group by 1, 2, 3
            ),
            twice as (
              select day, source, endpoint, count(*)::int as keys_twice
              from (
                select day, source, endpoint, fetch_key
                from cov_base
                where ok and fetch_key is not null and repeat_reason is null
                group by 1, 2, 3, 4
                having count(*) > 1
              ) rep
              group by 1, 2, 3
            ),
            totals as (
              select day, source, endpoint, count(*)::int as calls,
                     (count(*) filter (where fetch_key is null))::int as no_key,
                     round(count(*) filter (where run_key is not null)::numeric / count(*), 4)::text as run_share,
                     round(count(*) filter (where run_key is not null)::numeric / nullif(count(distinct run_key), 0), 1)::text as calls_per_run
              from cov_base
              group by 1, 2, 3
            ),
            cov as (
              select 'cov'::text as row_kind,
                     jsonb_build_object(
                       'day', to_char(t.day, 'YYYY-MM-DD'),
                       'source', t.source,
                       'endpoint', t.endpoint,
                       'calls', t.calls,
                       'no_key', t.no_key,
                       'by_reason', coalesce(r.by_reason, '{{}}'::jsonb),
                       'keys_twice', coalesce(w.keys_twice, 0),
                       'run_share', t.run_share,
                       'calls_per_run', t.calls_per_run
                     ) as row_data
              from totals t
              left join per_reason r using (day, source, endpoint)
              left join twice w using (day, source, endpoint)
            )
            select row_kind, row_data from win
            union all
            select row_kind, row_data from pk
            union all
            select row_kind, row_data from cov
            """,
            ("%1302%", "%rate limit%", "%1302%", LEDGER_COVERAGE_DAYS),
            table_check="staging.api_call_ledger",
            label="ledger_bundle",
            timings=timings,
            degraded=degraded,
        )
        ledger_window = [dict(r["row_data"]) for r in ledger_bundle if r.get("row_kind") == "window"]
        peak_rows = [dict(r["row_data"]) for r in ledger_bundle if r.get("row_kind") == "peak"]
        ledger_cov = sorted(
            [dict(r["row_data"]) for r in ledger_bundle if r.get("row_kind") == "cov"],
            key=lambda x: (str(x.get("source") or ""), str(x.get("endpoint") or "")),
        )
        ledger_cov.sort(key=lambda x: str(x.get("day") or ""), reverse=True)
        traffic, usage_rows, model_1302_by_day = _aggregate_ledger_window_rows(ledger_window)
        peak_by_source = {str(r["source"]): r for r in peak_rows if r.get("source") is not None}
        for u in usage_rows:
            if p := peak_by_source.get(str(u.get("source") or "")):
                u["peak_1s_24h"] = int(p.get("peak_1s_24h") or 0)
                u["peak_30s_24h"] = int(p.get("peak_30s_24h") or 0)
                u["peak_60s_24h"] = int(p.get("peak_60s_24h") or 0)
                u["kline_stocks_7d"] = int(p.get("kline_stocks_7d") or 0)
        capacity = _build_vendor_capacity(contract, normalized_env, usage_rows)
        recent_calls = _optional_rows(
            cur,
            "select l.id, to_char(l.called_at at time zone 'utc', 'YYYY-MM-DD HH24:MI:SS\"Z\"') as called_at, "
            "l.source, l.endpoint, l.caller, l.ok, l.status_code, l.duration_ms, left(l.error, 160) as error, l.run_key "
            "from staging.api_call_ledger l order by l.called_at desc, l.id desc limit 40",
            label="recent_calls",
            timings=timings,
            degraded=degraded,
        )
        question_cov = _optional_rows(
            cur,
            QUESTION_COVERAGE_SQL,
            label="question_coverage",
            timings=timings,
            degraded=degraded,
        )
        confidence = [
            _summarize_confidence_row(r)
            for r in _optional_rows(
                cur,
                CONFIDENCE_REPORT_SQL,
                label="confidence",
                timings=timings,
                degraded=degraded,
            )
        ]
        oracle_outcomes = _attach_wilson_upper_bounds(
            _optional_rows(
                cur,
                ORACLE_OUTCOMES_SQL,
                label="oracle_outcomes",
                timings=timings,
                degraded=degraded,
            )
        )
        oracle_disagreements = _optional_rows(
            cur,
            ORACLE_DISAGREEMENTS_SQL,
            label="oracle_disagreements",
            timings=timings,
            degraded=degraded,
        )
        served_heads = _optional_rows(
            cur,
            SERVED_HEADS_SQL,
            label="served_heads",
            timings=timings,
            degraded=degraded,
        )
        served_artifacts = _optional_rows(
            cur,
            "select artifact_key, lane, schedule_name, universe_like, family, served_to, wired "
            "from mart.served_artifact order by lane, artifact_key",
            label="served_artifacts",
            timings=timings,
            degraded=degraded,
        )
        output_invariants = _optional_rows(
            cur,
            """
            select distinct on (invariant_id)
              invariant_id, kind, population, violation_count, deferred, sample_rows, dagster_run_id,
              to_char(checked_at at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as checked_at
            from ops.output_invariant_results
            order by invariant_id, checked_at desc, result_id desc
            """,
            label="output_invariants",
            timings=timings,
            degraded=degraded,
        )
        critical_invariants = [r for r in output_invariants if str(r.get("kind") or "") in ("critical", "hard")]
        fact_invariants = [r for r in output_invariants if str(r.get("kind") or "") not in ("critical", "hard")]
        output_invariant_summary = {
            "critical_violations": sum(int(r.get("violation_count") or 0) for r in critical_invariants),
            "fact_violations": sum(int(r.get("violation_count") or 0) for r in fact_invariants),
            "critical_held": sum(1 for r in critical_invariants if int(r.get("violation_count") or 0) == 0),
            "critical_total": len(critical_invariants),
            "fact_held": sum(1 for r in fact_invariants if int(r.get("violation_count") or 0) == 0),
            "fact_total": len(fact_invariants),
        }
        llm_usage = _optional_rows(
            cur,
            f"""
            select to_char((started_at at time zone 'utc')::date, 'YYYY-MM-DD') as day,
                   provider,
                   coalesce(served_model, model) as served_model,
                   standard,
                   count(*)::int as calls,
                   coalesce(sum(prompt_tokens), 0)::bigint as prompt_tokens,
                   coalesce(sum(completion_tokens), 0)::bigint as completion_tokens,
                   (coalesce(sum(prompt_tokens), 0) + coalesce(sum(completion_tokens), 0))::bigint as total_tokens,
                   -- staging.model_invocations.cost currently records total_tokens, not USD
                   coalesce(sum(cost), 0)::text as cost,
                   'total_tokens_proxy'::text as cost_basis,
                   (count(*) filter (where status_code is distinct from 200))::int as error_calls,
                   (count(*) filter (where status_code = 200 and (
                       decision->>'outcome' in ('abstained', 'invalid')
                       or (
                           not (decision ? 'outcome') and (
                               (decision ? 'value' and decision->>'value' is null)
                               or (decision ? 'growth_pct' and decision->>'growth_pct' is null)
                               or (standard = 'xhs_card' and coalesce(decision->>'html', '') = '')
                               or (decision ? 'partners' and jsonb_typeof(decision->'partners') = 'array'
                                   and jsonb_array_length(decision->'partners') = 0)
                               or (decision ? 'verdicts' and jsonb_typeof(decision->'verdicts') = 'array'
                                   and not exists (
                                       select 1 from jsonb_array_elements_text(decision->'verdicts') as v(val)
                                       where v.val is not null and v.val <> 'null'
                                   ))
                           )
                       )
                   )))::int as refusal_calls,
                   (count(*) filter (where status_code = 200 and (
                       decision->>'outcome' = 'abstained'
                       or (
                           not (decision ? 'outcome') and (
                               (decision ? 'value' and decision->>'value' is null)
                               or (decision ? 'growth_pct' and decision->>'growth_pct' is null)
                               or (decision ? 'partners' and jsonb_typeof(decision->'partners') = 'array'
                                   and jsonb_array_length(decision->'partners') = 0)
                               or (decision ? 'verdicts' and jsonb_typeof(decision->'verdicts') = 'array'
                                   and not exists (
                                       select 1 from jsonb_array_elements_text(decision->'verdicts') as v(val)
                                       where v.val is not null and v.val <> 'null'
                                   ))
                           )
                       )
                   )))::int as abstained_calls,
                   (count(*) filter (where status_code = 200 and (
                       decision->>'outcome' = 'invalid'
                       or (not (decision ? 'outcome') and standard = 'xhs_card' and coalesce(decision->>'html', '') = '')
                   )))::int as invalid_calls
            from staging.model_invocations
            where started_at >= {UTC_DAY_START_SQL} - interval '13 days'
            group by 1, 2, 3, 4
            order by 1 desc, calls desc
            limit 100
            """,
            label="llm_usage",
            timings=timings,
            degraded=degraded,
        )
        backfill_health = _optional_rows(
            cur,
            """
            select id, source, metric, value::text as value, note,
                   to_char(logged_at at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as logged_at
            from staging.ingestion_health_log
            order by logged_at desc, id desc
            limit 40
            """,
            label="backfill_health",
            timings=timings,
            degraded=degraded,
        )
        global _DB_HYGIENE_CACHE
        now_mono = time.monotonic()
        db_hygiene: dict[str, Any] | None = None
        if database_url is None:
            with _DB_HYGIENE_LOCK:
                if _DB_HYGIENE_CACHE is not None and now_mono - _DB_HYGIENE_CACHE[0] < _DB_HYGIENE_CACHE_TTL_SECONDS:
                    db_hygiene = _DB_HYGIENE_CACHE[1]
        if db_hygiene is None:
            stats_reset_rows = _optional_rows(
                cur,
                "select to_char(stats_reset at time zone 'utc', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') as stats_reset "
                "from pg_stat_database where datname = current_database()",
                label="db_hygiene_reset",
                timings=timings,
                degraded=degraded,
            )
            zero_scan_indexes = _optional_rows(
                cur,
                "select s.schemaname, s.relname as table_name, s.indexrelname as index_name, "
                "pg_relation_size(s.indexrelid)::bigint as size_bytes "
                "from pg_stat_user_indexes s "
                "join pg_index i on i.indexrelid = s.indexrelid "
                "where s.schemaname in ('raw', 'staging', 'mart', 'ops', 'app') "
                "  and not i.indisprimary and not i.indisunique and s.idx_scan = 0 "
                "order by pg_relation_size(s.indexrelid) desc, s.schemaname, s.relname, s.indexrelname limit 50",
                label="db_hygiene_zero_scan",
                timings=timings,
                degraded=degraded,
            )
            idle_tables = _optional_rows(
                cur,
                "select schemaname, relname as table_name, coalesce(n_live_tup, 0)::bigint as n_live_tup, "
                "(coalesce(seq_scan, 0) + coalesce(idx_scan, 0))::bigint as total_scans, "
                "pg_total_relation_size(relid)::bigint as size_bytes "
                "from pg_stat_user_tables "
                "where schemaname in ('raw', 'staging', 'mart', 'ops', 'app') "
                "  and coalesce(seq_scan, 0) = 0 and coalesce(idx_scan, 0) = 0 "
                "order by n_live_tup desc, pg_total_relation_size(relid) desc, schemaname, relname limit 50",
                label="db_hygiene_idle_tables",
                timings=timings,
                degraded=degraded,
            )
            db_hygiene = {
                "stats_reset": stats_reset_rows[0].get("stats_reset") if stats_reset_rows else None,
                "zero_scan_indexes": zero_scan_indexes,
                "idle_tables": idle_tables,
            }
            if database_url is None and not any(lbl.startswith("db_hygiene_") for lbl in degraded):
                with _DB_HYGIENE_LOCK:
                    _DB_HYGIENE_CACHE = (now_mono, db_hygiene)
        non_canary_ids = [
            r["run_id"]
            for r in recent_status
            if not any(str(r.get("universe_id") or "").startswith(pat.rstrip("%")) for pat in sentinel_likes)
        ]
        implausible_rows: list[dict[str, Any]] = []
        if non_canary_ids:
            q_rows = _optional_rows(
                cur,
                "select run_id, coalesce((payload->>'implausible_count')::int, 0)::int as implausible "
                "from mart.datahub_quality_report where run_id = any(%s::text[])",
                (non_canary_ids,),
                label="quality_report_by_ids",
                timings=timings,
                degraded=degraded,
            )
            q_by_run = {str(q["run_id"]): int(q["implausible"]) for q in q_rows}
            for r in recent_status:
                rid = str(r["run_id"])
                if rid in q_by_run:
                    imp = q_by_run[rid]
                    implausible_rows.append(
                        {
                            "check": "plausibility sign checks",
                            "verdict": "pass" if imp == 0 else "violations",
                            "detail": f"{imp} implausible cells in the newest report",
                        }
                    )
                    break
        if not implausible_rows:
            implausible_rows = _optional_rows(
                cur,
                f"select 'plausibility sign checks' as check, "
                f"case when coalesce((q.payload->>'implausible_count')::int, 0) = 0 then 'pass' else 'violations' end as verdict, "
                f"coalesce(q.payload->>'implausible_count', '0') || ' implausible cells in the newest report' as detail "
                f"from mart.datahub_quality_report q join ops.capture_status s using (run_id) "
                f"where {NON_CANARY_UNIVERSE_WHERE} and s.cutoff >= now() - interval '30 days' "
                "order by s.cutoff desc limit 1",
                (sentinel_likes,),
                label="quality_report_fallback",
                timings=timings,
                degraded=degraded,
            )
        runs_24h = [r for r in recent_status if r.get("in_24h")]
        unchanged_24h = sum(int(r.get("unchanged_count") or 0) for r in runs_24h)
        validation = implausible_rows + [
            {
                "check": "cross-run reuse (24h)",
                "verdict": "active" if unchanged_24h > 0 else "idle",
                "detail": f"{unchanged_24h} vendor fetches avoided across {len(runs_24h)} runs",
            }
        ]
        backup_status = read_backup_status(settings.backup_manifest_path, settings.restore_rehearsal_status_path)
        total_ms = round((time.perf_counter() - req_t0) * 1000.0, 1)
        logger.info(
            "datahub_stats cache=miss total_ms=%.1f degraded=%s sections=%s",
            total_ms,
            degraded or [],
            timings,
        )
        if degraded and stale_fallback is not None:
            logger.warning("datahub_stats serving stale cache after section timeout(s): %s", degraded)
            return stale_fallback
        stats = DatahubStatsResponse(
            sources=sources,
            capture_runs=capture_runs,
            validation=validation,
            capacity=capacity,
            model_1302_by_day=model_1302_by_day,
            traffic=traffic,
            recent_calls=recent_calls,
            ledger_coverage=ledger_cov,
            question_coverage=question_cov,
            confidence=confidence,
            oracle_outcomes=oracle_outcomes,
            served_heads=served_heads,
            served_artifacts=served_artifacts,
            output_invariants=output_invariants,
            output_invariant_summary=output_invariant_summary,
            oracle_disagreements=oracle_disagreements,
            llm_usage=llm_usage,
            backfill_health=backfill_health,
            db_hygiene=db_hygiene,
            backup_status=backup_status,
        )
        result = stats.model_copy(update={"diff": build_datahub_fact_diff(stats)})
        if watermark is not None and not degraded:
            with _DATAHUB_STATS_LOCK:
                _DATAHUB_STATS_CACHE = (time.monotonic(), watermark, result)
        return result

    try:
        return with_ops_reader(_q, database_url=database_url)
    except psycopg.Error as exc:
        if stale_fallback is not None:
            logger.warning("datahub_stats serving stale cache after psycopg.Error: %s", exc)
            return stale_fallback
        raise


def get_admin_settings(*, database_url: str | None = None) -> AdminSettingsResponse:
    """Return global contract, threshold, freshness-limit, capacity, and sentinel settings."""
    contract = load_environment_contract()
    high_from, medium_from = confidence_band_thresholds()
    thresholds = {"high_from": str(high_from), "medium_from": str(medium_from)}

    def _q(cur: Any) -> AdminSettingsResponse:
        env_rows = _optional_rows(cur, "select environment from mart.environment_identity limit 1")
        env_name = (
            str(env_rows[0]["environment"]) if env_rows and env_rows[0].get("environment") else settings.environment
        )
        normalized_env = contract.normalize_environment(env_name)
        freshness_limits = _optional_rows(
            cur,
            "select limit_key, hours from mart.freshness_limit order by limit_key",
            table_check="mart.freshness_limit",
        )
        cap = contract.code_server_capacity
        ms = contract.model_seat
        environments = [
            {
                "environment": env_key,
                "trigger": env_spec.trigger,
                "live_vendor_calls": bool(env_spec.live_vendor_calls),
                "universes": [{"key": u.key, "status": u.status} for u in env_spec.universes],
                "list_refresh": list(env_spec.list_refresh),
                "ticks": sorted(env_spec.ticks.keys()),
            }
            for env_key, env_spec in sorted(contract.environments.items())
        ]
        universes = [
            {
                "key": u_key,
                "label": u.label,
                "region": u.region,
                "id_prefix": u.id_prefix,
                "lane_name": u.lane_name,
                "membership_kind": u.membership.kind,
                "roles": list(u.roles),
                "price_series": bool(u.price_series),
                "is_sentinel": bool(u.is_sentinel),
                "cron": {env_k: cron_expr for env_k, cron_expr in sorted(u.cron.items())},
            }
            for u_key, u in sorted(contract.universes.items())
        ]
        vendor_accounts = []
        for acct_name, acct in sorted(contract.vendor_accounts.accounts.items()):
            share = contract.account_share(acct_name, normalized_env)
            vendor_accounts.append(
                {
                    "account": acct_name,
                    "holder": acct.holder,
                    "environment": share.environment,
                    "percent": share.percent,
                    "seats": list(acct.seats),
                    "outside_consumers": bool(acct.outside_consumers),
                    "limits": [
                        {
                            "limit_id": lim.limit_id,
                            "unit": lim.unit,
                            "window_seconds": lim.window_seconds,
                            "amount": lim.amount,
                            "share": lim.share,
                        }
                        for lim in share.limits
                    ],
                }
            )
        return AdminSettingsResponse(
            environment=normalized_env or env_name or "unknown",
            contract_version=contract.contract_version,
            schema_version=int(contract.schema_version),
            utilization_ceiling=float(UTILIZATION_CEILING),
            confidence_thresholds=thresholds,
            freshness_limits=freshness_limits,
            environments=environments,
            universes=universes,
            vendor_accounts=vendor_accounts,
            code_server_capacity={
                "ceiling_mib": cap.ceiling_mib,
                "usable_mib": cap.usable_mib,
                "server_mib": cap.server_mib,
                "run_mib": cap.run_mib,
                "max_concurrent_runs": cap.max_concurrent_runs,
                "max_waiting_runs": cap.max_waiting_runs,
                "server_processes": cap.server_processes,
                "processes_per_run": cap.processes_per_run,
            },
            model_seat={
                "seat": ms.seat,
                "shared_credential": ms.shared_credential,
                "measured_at": ms.measured_at,
                "retry": {
                    "max_attempts": ms.retry.max_attempts,
                    "deadline_seconds": ms.retry.deadline_seconds,
                },
                "environments": {
                    env_k: {
                        "max_concurrent_calls": lim.max_concurrent_calls,
                        "calls_per_minute": lim.calls_per_minute,
                        "probe_cron": ms.probe_cron(env_k),
                        "decoding_version": lim.decoding_version,
                    }
                    for env_k, lim in sorted(ms.environments.items())
                },
            },
            sentinels=[
                {
                    "ticker": s.ticker,
                    "issuer_id": s.issuer_id,
                    "listing_id": s.listing_id,
                    "trait": s.trait,
                    "defect_refs": list(s.defect_refs),
                }
                for s in contract.sentinels
            ],
            metric_applicability=[
                {
                    "metric": e.metric,
                    "universe": e.universe,
                    "ticker": e.ticker,
                    "status": e.status,
                    "reason": e.reason,
                    "approved_by": e.approved_by,
                    "tracking_issue": e.tracking_issue,
                }
                for e in contract.metric_applicability
            ],
            standards_plane_schedules=(
                sps.model_dump(mode="json")
                if (sps := getattr(contract, "standards_plane_schedules", None)) is not None
                and hasattr(sps, "model_dump")
                else dict(sps or {})
            ),
        )

    return with_ops_reader(_q, database_url=database_url)


def trigger_pipeline(
    principal_id: str, req: TriggerPipelineRequest, *, database_url: str | None = None
) -> TriggerPipelineResponse:
    contract = load_environment_contract()
    requested = (req.job_name or req.pipeline or req.universe or "").strip().lower()
    raw_job = (req.job_name or req.pipeline or "").strip().lower()
    effective_kind: Literal["capture", "card_materialization", "deepening"]
    if req.kind is not None:
        effective_kind = req.kind
    elif raw_job == "research_card_materialization_pipeline" or req.card_kind is not None:
        effective_kind = "card_materialization"
    elif raw_job == "deepen_uncertain_cells_pipeline":
        effective_kind = "deepening"
    else:
        effective_kind = "capture"

    cfg: dict[str, Any] = {}
    force_fetch = False
    if effective_kind == "card_materialization":
        if req.card_kind is None:
            raise ValueError("card_kind is required when kind='card_materialization'")
        subject_key = (req.subject_key or "").strip()
        if not subject_key:
            raise ValueError("subject_key must be non-empty when kind='card_materialization'")
        norm_convention = normalize_peg_convention(req.convention)
        norm_universe = (
            "all"
            if req.card_kind != CardKind.RANKING and not (req.universe or "").strip()
            else (normalize_ranking_universe(req.universe) or "all")
        )
        cfg = {
            "card_kind": req.card_kind.value,
            "subject_key": subject_key,
            "convention": norm_convention,
            "universe": norm_universe,
        }
        if req.run_id and req.run_id.strip():
            cfg["run_id"] = req.run_id.strip()
        target_job = "research_card_materialization_pipeline"
    elif effective_kind == "deepening":
        target_universe = (req.universe or "").strip().lower() or "topt"
        if target_universe not in contract.universes:
            raise ValueError(f"unsupported universe for deepening: {target_universe}")
        max_cells = 8 if req.max_cells is None else int(req.max_cells)
        token_budget = 200_000 if req.token_budget is None else int(req.token_budget)
        if max_cells < 1:
            raise ValueError("max_cells must be >= 1")
        if token_budget < 1000:
            raise ValueError("token_budget must be >= 1000")
        default_threshold = str(confidence_band_thresholds()[1])
        threshold = (req.confidence_threshold or default_threshold).strip() or default_threshold
        cfg = {
            "universe": target_universe,
            "max_cells": max_cells,
            "token_budget": token_budget,
            "confidence_threshold": threshold,
        }
        target_job = "deepen_uncertain_cells_pipeline"
    else:
        allowed_jobs = {job_name(k): job_name(k) for k in contract.universes}
        if not requested:
            target_job = job_name("topt")
        elif requested in contract.universes:
            target_job = job_name(requested)
        elif requested in allowed_jobs:
            target_job = allowed_jobs[requested]
        else:
            raise ValueError(f"unsupported pipeline or universe: {requested}")
        force_fetch = bool(req.force_fetch)

    raw_idem = (req.idempotency_key or "").strip()
    if req.idempotency_key is not None and raw_idem and not _IDEMPOTENCY_KEY_RE.fullmatch(raw_idem):
        raise ValueError("invalid idempotency_key format")
    dedupe_key = raw_idem if raw_idem else str(uuid.uuid4())

    if req.executed_at:
        parsed_dt = datetime.fromisoformat(req.executed_at.replace("Z", "+00:00"))
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=UTC)
        executed_at_dt = parsed_dt.astimezone(UTC)
    else:
        executed_at_dt = datetime.now(UTC).replace(microsecond=0)

    executed_iso = executed_at_dt.isoformat()
    config_json = json.dumps(cfg, sort_keys=True)

    def _q(cur: Any) -> int:
        return enqueue_pipeline_trigger(
            cur,
            job_name=target_job,
            executed_at=executed_at_dt,
            requested_by=principal_id,
            dedupe_key=dedupe_key,
            force_fetch=force_fetch,
            config_json=config_json,
        )

    req_id = with_app_runtime(_q, database_url=database_url)
    return TriggerPipelineResponse(
        request_id=req_id,
        dedupe_key=dedupe_key,
        executed_at=executed_iso,
        force_fetch=force_fetch,
        job_name=target_job,
        run_key=f"manual:{dedupe_key}",
        kind=effective_kind,
        config=cfg,
    )


def request_head_rollback(
    principal_id: str, req: HeadRollbackRequest, *, database_url: str | None = None
) -> HeadRollbackResponse:
    universe_id = req.universe_id.strip()
    universe_version = req.universe_version.strip()
    factor_id = req.factor_id.strip()
    target_run_id = req.target_run_id.strip()
    reason = req.reason.strip()
    if not universe_id or not universe_version or not factor_id or not reason:
        raise ValueError("universe_id, universe_version, factor_id, and reason must be non-empty")
    if not target_run_id.startswith("capture-run:"):
        raise ValueError("target_run_id must start with 'capture-run:'")

    contract = load_environment_contract()

    def _read_env_and_validate_run(cur: Any) -> str:
        cur.execute("select environment from mart.environment_identity limit 1")
        row = cur.fetchone()
        env_val = (
            str(row["environment"])
            if row and row.get("environment")
            else contract.normalize_environment(req.environment or settings.environment)
        )
        cur.execute("select to_regclass('mart.current_pointer') as cp_reg, to_regclass('ops.capture_status') as cs_reg")
        reg = cur.fetchone()
        has_cp = bool(reg and reg.get("cp_reg") is not None)
        has_cs = bool(reg and reg.get("cs_reg") is not None)
        if has_cp or has_cs:
            found = False
            if has_cp:
                cur.execute(
                    "select 1 from mart.current_pointer "
                    "where environment = %s and universe_id = %s and factor_id = %s and target_run_id = %s limit 1",
                    (env_val, universe_id, factor_id, target_run_id),
                )
                found = cur.fetchone() is not None
            if not found and has_cs:
                cur.execute(
                    "select 1 from ops.capture_status where universe_id = %s and run_id = %s and complete limit 1",
                    (universe_id, target_run_id),
                )
                found = cur.fetchone() is not None
            if not found:
                raise ValueError(f"Unknown target_run_id {target_run_id!r}; choose an existing capture run")
        return env_val

    declared_env = with_ops_reader(_read_env_and_validate_run, database_url=database_url)
    if req.environment is not None and contract.normalize_environment(
        req.environment
    ) != contract.normalize_environment(declared_env):
        raise ValueError(f"environment {req.environment!r} does not match declared environment {declared_env!r}")

    dedupe_key = str(uuid.uuid4())

    def _insert(cur: Any) -> tuple[int, str]:
        cur.execute(
            """
            insert into ops.head_rollback_requests (
                environment, universe_id, universe_version, factor_id,
                target_run_id, reason, requested_by, dedupe_key
            )
            values (%s, %s, %s, %s, %s, %s, %s, %s)
            returning request_id, to_char(requested_at at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as requested_at
            """,
            (declared_env, universe_id, universe_version, factor_id, target_run_id, reason, principal_id, dedupe_key),
        )
        row = cur.fetchone()
        return int(row["request_id"]), str(row["requested_at"])

    req_id, requested_at = with_app_runtime(_insert, database_url=database_url)
    return HeadRollbackResponse(
        request_id=req_id,
        dedupe_key=dedupe_key,
        environment=declared_env,
        universe_id=universe_id,
        universe_version=universe_version,
        factor_id=factor_id,
        target_run_id=target_run_id,
        reason=reason,
        requested_at=requested_at,
    )


def build_datahub_fact_diff(stats: DatahubStatsResponse) -> dict[str, Any]:
    """Summarize per-universe question deltas and head withhold/staleness/hygiene state for AI/MCP consumers."""
    withheld_heads = [h for h in stats.served_heads if h.get("run_id") is None]
    stale_heads = [h for h in stats.served_heads if h.get("freshness") == "stale"]
    mismatched_reports = [
        {
            "universe_id": r.get("universe_id"),
            "report_run_id": r.get("report_run_id"),
            "served_head_run_id": r.get("served_head_run_id"),
        }
        for r in stats.question_coverage
        if r.get("matches_served_head") is False
    ]
    zero_scan_indexes = stats.db_hygiene.get("zero_scan_indexes", [])
    idle_tables = stats.db_hygiene.get("idle_tables", [])
    question_deltas: dict[str, Any] = {}
    for row in stats.question_coverage:
        universe_id = str(row.get("universe_id") or "")
        payload = row.get("payload")
        if not universe_id or not isinstance(payload, dict):
            continue
        q_map = payload.get("questions") or {}
        deltas = {
            q_key: q_val["change"]
            for q_key, q_val in q_map.items()
            if isinstance(q_val, dict) and q_val.get("change") is not None
        }
        question_deltas[universe_id] = {
            "previous_run_id": payload.get("previous_run_id"),
            "deltas": deltas,
        }
    return {
        "withheld_head_count": len(withheld_heads),
        "withheld_heads": withheld_heads,
        "stale_head_count": len(stale_heads),
        "stale_heads": stale_heads,
        "mismatched_report_count": len(mismatched_reports),
        "mismatched_reports": mismatched_reports,
        "zero_scan_index_count": len(zero_scan_indexes),
        "idle_table_count": len(idle_tables),
        "question_deltas": question_deltas,
    }


__all__ = [
    "AdminSettingsResponse",
    "CONFIDENCE_REPORT_SQL",
    "DatahubStatsResponse",
    "FAILED_JOB_ERRORS_SQL",
    "HeadRollbackRequest",
    "HeadRollbackResponse",
    "LEDGER_COVERAGE_DAYS",
    "NIGHTLY_VERDICTS_SQL",
    "NON_CANARY_UNIVERSE_WHERE",
    "ORACLE_DISAGREEMENTS_SQL",
    "ORACLE_OUTCOMES_SQL",
    "OpsDataEngineBuildDto",
    "OpsOverviewResponse",
    "OpsRunRowDto",
    "QUESTION_COVERAGE_SQL",
    "REGISTERED_RAW_SOURCE_FILTER",
    "ROLLBACK_QUEUE_SQL",
    "SERVED_HEADS_SQL",
    "SWEEP_RUN_SOURCE_REGEX_SOURCE",
    "TRIGGER_QUEUE_SQL",
    "TriggerPipelineRequest",
    "TriggerPipelineResponse",
    "UTC_DAY_START_SQL",
    "build_datahub_fact_diff",
    "get_admin_settings",
    "get_datahub_stats",
    "get_ops_overview",
    "governed_latest_per_universe_sql",
    "request_head_rollback",
    "trigger_pipeline",
]
