"""Postgres readers for served issuer modules and entity display maps (#42)."""

from __future__ import annotations

from typing import Any, Final, Literal, Protocol

import psycopg
from infra2_sdk.storage import Postgres
from psycopg.rows import dict_row
from pydantic import SerializerFunctionWrapHandler, model_serializer
from truealpha_contracts.common import FrozenModel, drop_none_fields
from truealpha_contracts.execution import AvailabilityStatus, InputEvidenceStatus

NO_SERVED_ROW: Final = "no_row_in_served_head"


class _ModuleRow(FrozenModel):
    run_id: str
    cutoff: str
    confidence: str
    reason_codes: tuple[str, ...]
    extractor: str
    availability_status: AvailabilityStatus
    source_evidence_status: InputEvidenceStatus


class SupplyChainPartnerDetail(FrozenModel):
    partner_id: str
    partner_name: str
    relation_type: str
    revenue_share: str | None = None
    confidence: str = "0"
    evidence_quote: str | None = None
    raw_ref: str | None = None


class SupplyChainScenarioExposure(FrozenModel):
    scenario_id: str
    shock_label: str
    target_role: str
    shock_magnitude: str
    exposure_score: str | None = None
    propagated_shock: str | None = None
    affected_partners: int = 0
    shock_model_version: str = "supply-chain-shock:v1"
    claim_class: str = "scenario_only"


class AnalystSummaryDetail(FrozenModel):
    analyst_id: str
    analyst_name: str
    institution: str | None = None
    latest_rating: int
    latest_date: str | None = None
    latest_target_price: str | None = None
    matured_calls: int = 0
    hit_rate: str | None = None
    avg_realized_return: str | None = None
    confidence: str = "0"
    vendor_timestamp: bool = True


class SupplyChainExposure(_ModuleRow):
    exposure_score: str | None
    direct_partners: int
    suppliers_count: int
    customers_count: int
    max_partner_share: str
    partners: tuple[SupplyChainPartnerDetail, ...] = ()
    scenario_exposures: tuple[SupplyChainScenarioExposure, ...] = ()


class AnalystRatings(_ModuleRow):
    consensus_rating: str | None
    target_price: str | None
    track_record_score: str | None = None
    analysts_count: int
    buy_count: int
    hold_count: int
    sell_count: int
    analysts: tuple[AnalystSummaryDetail, ...] = ()

    @model_serializer(mode="wrap")
    def _omit_unset(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return drop_none_fields(handler(self), "track_record_score")

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: Any, handler: Any) -> dict[str, Any]:
        if handler.mode == "serialization":
            stripped = dict(core_schema)
            stripped.pop("serialization", None)
            return dict(handler(stripped))
        return dict(handler(core_schema))


class IssuerModuleUnavailable(FrozenModel):
    issuer_id: str
    module: Literal["supply_chain_exposure", "analyst_ratings"]
    reason: Literal["no_row_in_served_head"] = NO_SERVED_ROW


class IssuerModuleReader(Protocol):
    def supply_chain_exposure(self, issuer_id: str) -> SupplyChainExposure | None: ...
    def analyst_ratings(self, issuer_id: str) -> AnalystRatings | None: ...


__all__ = [
    "ANALYST_RATINGS_SQL",
    "AnalystRatings",
    "AnalystSummaryDetail",
    "IssuerModuleReader",
    "IssuerModuleUnavailable",
    "NO_SERVED_ROW",
    "PostgresIssuerModuleReader",
    "SUPPLY_CHAIN_EXPOSURE_SQL",
    "SupplyChainExposure",
    "SupplyChainPartnerDetail",
    "SupplyChainScenarioExposure",
    "_display_keys_for_row",
    "issuer_identity_sql",
    "load_entity_display_map",
    "resolve_issuer_candidates_from_cursor",
    "resolve_issuer_id_candidates_batch",
    "resolve_issuer_identity_from_cursor",
]

_IDENTITY_MATCH_SQL = (
    "ei.entity_id::text = lower(inp.q) or ei.legacy_id = inp.q or upper(ei.legacy_id) = upper(inp.q)"
    " or upper(ei.current_ticker) = upper(inp.q)"
    " or (ei.listing_id is not null and upper(split_part(ei.listing_id, ':', 3)) = upper(inp.q))"
    " or (inp.q ~* '^listing:[0-9a-z]{4}:[0-9a-z.\\-]+$'"
    "     and (upper(ei.current_ticker) = upper(split_part(inp.q, ':', 3))"
    "          or lower(ei.listing_id) = lower(inp.q)))"
    " or (regexp_replace(inp.q, '^(?:issuer:cik:|company:cik:|cik:)', '', 'i') ~ '^[0-9]{1,10}$'"
    "     and btrim(coalesce(ei.cik, '')) ~ '^[0-9]{1,10}$'"
    "     and lpad(btrim(ei.cik), 10, '0') = lpad(regexp_replace(inp.q, '^(?:issuer:cik:|company:cik:|cik:)', '', 'i'), 10, '0'))"
    " or upper(ei.lei) = upper(regexp_replace(inp.q, '^(?:issuer:lei:|company:lei:|lei:)', '', 'i'))"
)


def issuer_identity_sql(column: str, placeholder: str = "%s") -> str:
    return (
        f"({column} = {placeholder} or {column} in (select ei.entity_id::text from mart.entity_identity ei cross join (select btrim({placeholder}::text) as q) inp where {_IDENTITY_MATCH_SQL})"
        f" or {column} in (select ei.legacy_id from mart.entity_identity ei cross join (select btrim({placeholder}::text) as q) inp where ei.legacy_id is not null and ({_IDENTITY_MATCH_SQL})))"
    )


_RESOLVE_BATCH_CANDIDATES_SQL = """
with raw_inputs as materialized (
  select u.raw_q,
         btrim(u.raw_q) as q,
         lower(btrim(u.raw_q)) as q_low,
         upper(btrim(u.raw_q)) as q_up,
         case
           when lower(btrim(u.raw_q)) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
             then lower(btrim(u.raw_q))::uuid
         end as q_uuid,
         case
           when btrim(u.raw_q) ~* '^listing:[0-9a-z]{4}:[0-9a-z.\\-]+$'
             then lower(btrim(u.raw_q))
         end as q_listing_low,
         case
           when btrim(u.raw_q) ~* '^listing:[0-9a-z]{4}:[0-9a-z.\\-]+$'
             then upper(split_part(btrim(u.raw_q), ':', 3))
         end as q_listing_ticker,
         case
           when regexp_replace(btrim(u.raw_q), '^(?:issuer:cik:|company:cik:|cik:)', '', 'i') ~ '^[0-9]{1,10}$'
             then lpad(regexp_replace(btrim(u.raw_q), '^(?:issuer:cik:|company:cik:|cik:)', '', 'i'), 10, '0')
         end as q_cik10,
         upper(regexp_replace(btrim(u.raw_q), '^(?:issuer:lei:|company:lei:|lei:)', '', 'i')) as q_lei
  from unnest(%s::text[]) as u(raw_q)
), matched as (
  select r.raw_q, ei.entity_id, ei.legacy_id, ei.current_ticker, ei.cik, ei.lei, ei.listing_id
  from raw_inputs r
  join mart.entity_identity ei on ei.entity_id = r.q_uuid
  where r.q_uuid is not null
  union
  select r.raw_q, ei.entity_id, ei.legacy_id, ei.current_ticker, ei.cik, ei.lei, ei.listing_id
  from raw_inputs r
  join mart.entity_identity ei on ei.legacy_id = r.q
  where ei.legacy_id is not null
  union
  select r.raw_q, ei.entity_id, ei.legacy_id, ei.current_ticker, ei.cik, ei.lei, ei.listing_id
  from raw_inputs r
  join mart.entity_identity ei on upper(ei.legacy_id) = r.q_up
  where ei.legacy_id is not null
  union
  select r.raw_q, ei.entity_id, ei.legacy_id, ei.current_ticker, ei.cik, ei.lei, ei.listing_id
  from raw_inputs r
  join mart.entity_identity ei on upper(ei.current_ticker) = coalesce(r.q_listing_ticker, r.q_up)
  where ei.current_ticker is not null
  union
  select r.raw_q, ei.entity_id, ei.legacy_id, ei.current_ticker, ei.cik, ei.lei, ei.listing_id
  from raw_inputs r
  join mart.entity_identity ei on upper(split_part(ei.listing_id, ':', 3)) = r.q_up
  where ei.listing_id is not null
  union
  select r.raw_q, ei.entity_id, ei.legacy_id, ei.current_ticker, ei.cik, ei.lei, ei.listing_id
  from raw_inputs r
  join mart.entity_identity ei on lower(ei.listing_id) = r.q_listing_low
  where r.q_listing_low is not null and ei.listing_id is not null
  union
  select r.raw_q, ei.entity_id, ei.legacy_id, ei.current_ticker, ei.cik, ei.lei, ei.listing_id
  from raw_inputs r
  join mart.entity_identity ei on lpad(btrim(ei.cik), 10, '0') = r.q_cik10
  where r.q_cik10 is not null and ei.cik is not null and btrim(ei.cik) ~ '^[0-9]{1,10}$'
  union
  select r.raw_q, ei.entity_id, ei.legacy_id, ei.current_ticker, ei.cik, ei.lei, ei.listing_id
  from raw_inputs r
  join mart.entity_identity ei on upper(ei.lei) = r.q_lei
  where ei.lei is not null and r.q_lei <> ''
)
select raw_q, entity_id::text as entity_id, legacy_id, current_ticker, cik, lei, listing_id
from matched
"""
_BASIC_INFO_BRIDGE_SQL = (
    "with params as ("
    " select %s::text[] as ids,"
    " %s::text[] as ciks_check,"
    " %s::text[] as ciks,"
    " %s::text[] as tickers_check,"
    " %s::text[] as tickers"
    "), matched_ids as ("
    " select ei.entity_id"
    " from mart.entity_identity ei, params"
    " where ei.kind = 'issuer' and ei.entity_id::text = any(params.ids)"
    " union"
    " select ei.entity_id"
    " from mart.entity_identity ei, params"
    " where ei.kind = 'issuer'"
    " and cardinality(params.ciks_check) > 0"
    " and ei.cik is not null"
    " and lpad(btrim(ei.cik), 10, '0') = any(params.ciks)"
    " union"
    " select ei.entity_id"
    " from mart.entity_identity ei, params"
    " where ei.kind = 'issuer'"
    " and cardinality(params.tickers_check) > 0"
    " and ei.current_ticker is not null"
    " and upper(ei.current_ticker) = any(params.tickers)"
    " union"
    " select p.issuer_id as entity_id"
    " from mart.issuer_profiles p, params"
    " where cardinality(params.ciks_check) > 0"
    " and p.cik = any(array("
    " select c::integer from unnest(params.ciks) as c"
    " where c ~ '^[0-9]{1,10}$' and c::bigint between 1 and 2147483647"
    " ))"
    ")"
    " select ei.entity_id::text as issuer_id,"
    " nullif(btrim(coalesce(lpad(p.cik::text, 10, '0'), ei.cik)), '') as cik,"
    " nullif(upper(btrim(coalesce("
    " case when split_part(ei.listing_id, ':', 2) in ('xnas', 'xnys', 'arcx', 'bats')"
    " then nullif(upper(split_part(ei.listing_id, ':', 3)), '') end,"
    " ei.current_ticker"
    " ))), '') as primary_ticker"
    " from matched_ids m"
    " join mart.entity_identity ei on ei.entity_id = m.entity_id and ei.kind = 'issuer'"
    " left join lateral ("
    " select p.cik"
    " from mart.issuer_profiles p"
    " where p.issuer_id = ei.entity_id"
    " or (ei.cik ~ '^[0-9]+$' and ei.cik::bigint between 1 and 2147483647 and p.cik = ei.cik::integer)"
    " order by (p.issuer_id = ei.entity_id) desc, p.knowable_at desc, p.recorded_at desc"
    " limit 1"
    " ) p on true"
)
ENTITY_DISPLAY_SQL = (
    "select ei.entity_id::text as issuer_id, "
    "coalesce("
    "case when split_part(ei.listing_id, ':', 2) in ('xnas', 'xnys', 'arcx', 'bats') "
    "then nullif(upper(split_part(ei.listing_id, ':', 3)), '') end, "
    "nullif(btrim(ei.current_ticker), '')) as ticker, "
    "nullif(btrim(ei.name), '') as display_name, "
    "ei.legacy_id, nullif(btrim(ei.cik), '') as cik, nullif(btrim(ei.lei), '') as lei "
    "from mart.entity_identity ei where ei.kind = 'issuer' "
    "order by (ei.listing_id is not null) desc, (ei.current_ticker is not null) desc, ei.entity_id::text"
)


def _display_keys_for_row(row: dict[str, Any]) -> tuple[str, ...]:
    """Return canonical and legacy lookup keys covered by a `mart.entity_identity` display row."""
    keys: list[str] = []
    for raw in (row.get("issuer_id"), row.get("legacy_id")):
        if isinstance(raw, str) and (clean := raw.strip()) and clean not in keys:
            keys.append(clean)
    if isinstance(cik := row.get("cik"), str) and (clean_cik := cik.strip()):
        padded = clean_cik.zfill(10)
        unpadded = padded.lstrip("0") or "0"
        for cand in (
            f"issuer:cik:{padded}",
            f"company:cik:{padded}",
            f"company:cik:{unpadded}",
            f"issuer:cik:{unpadded}",
        ):
            if cand not in keys:
                keys.append(cand)
    if isinstance(lei := row.get("lei"), str) and (clean_lei := lei.strip()):
        cand = f"issuer:lei:{clean_lei}"
        if cand not in keys:
            keys.append(cand)
    return tuple(keys)


def _query_rows(database_url: str, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with (
        Postgres(url=database_url, connect_timeout=5.0).connection() as conn,
        conn.cursor(row_factory=dict_row) as cur,
    ):
        cur.execute("set local role mart_readonly")
        cur.execute("select set_config('statement_timeout', '5s', true)")
        cur.execute(sql, params)
        rows = cur.fetchall()
        cur.execute("reset role")
        return rows


def load_entity_display_map(database_url: str | None) -> dict[str, tuple[str, str]]:
    merged: dict[str, tuple[str, str]] = {}
    if not database_url:
        return merged
    try:
        rows = _query_rows(database_url, ENTITY_DISPLAY_SQL)
    except psycopg.Error:
        return merged
    for row in rows:
        iid = str(row.get("issuer_id") or "").strip()
        leg = str(row.get("legacy_id") or "").strip()
        t = str(row.get("ticker") or "").strip()
        n = str(row.get("display_name") or "").strip()
        label = (n if n.startswith(f"{t} ·") else f"{t} · {n}") if (t and n) else (t or n)
        if label:
            entry = (t or iid or leg, label)
            for idx, key in enumerate(_display_keys_for_row(row)):
                if idx == 0:
                    merged[key] = entry
                else:
                    merged.setdefault(key, entry)
            if t:
                merged.setdefault(t, entry)
                merged.setdefault(t.upper(), entry)
    return merged


def _module_sql(table: str, alias: str, cols: str, *, where_issuer: str | None = None) -> str:
    issuer_pred = where_issuer or issuer_identity_sql(f"{alias}.issuer_id", "%s")
    return (
        f"select {alias}.run_id, to_char({alias}.cutoff at time zone 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') as cutoff, {cols}, "
        f"{alias}.confidence::text as confidence, {alias}.reason_codes, {alias}.extractor, coalesce({alias}.availability_status, 'unavailable') as availability_status, "
        f"coalesce({alias}.source_evidence_status, 'degraded') as source_evidence_status "
        f"from {table} {alias} where {issuer_pred} and {alias}.run_id in ("
        "select h.run_id from mart.served_head h "
        "join mart.served_artifact sa on sa.artifact_key = h.artifact_key "
        "where h.run_id is not null and sa.served_to = 'consumers'"
        ") "
        f"order by ({alias}.availability_status = 'available') desc, {alias}.cutoff desc, {alias}.created_at desc limit 1"
    )


_SUPPLY_CHAIN_COLS = (
    "s.exposure_score::text as exposure_score, s.direct_partners, s.suppliers_count, "
    "s.customers_count, s.max_partner_share::text as max_partner_share, "
    "coalesce(s.partners_json, '[]'::jsonb) as partners, "
    "coalesce(s.scenario_exposures_json, '[]'::jsonb) as scenario_exposures"
)
_ANALYST_RATINGS_COLS = (
    "r.consensus_rating::text as consensus_rating, "
    "coalesce(r.target_price::text, "
    "(select substring(rc from '^target_price:([0-9.]+)$') from unnest(r.reason_codes) as rc where rc like 'target_price:%%' limit 1)) as target_price, "
    "r.track_record_score::text as track_record_score, "
    "r.analysts_count, r.buy_count, r.hold_count, r.sell_count, "
    "coalesce(r.analysts_json, '[]'::jsonb) as analysts"
)
SUPPLY_CHAIN_EXPOSURE_SQL = _module_sql("mart.issuer_supply_chain_exposure", "s", _SUPPLY_CHAIN_COLS)
ANALYST_RATINGS_SQL = _module_sql("mart.issuer_analyst_ratings", "r", _ANALYST_RATINGS_COLS)
_SUPPLY_CHAIN_BY_IDS_SQL = _module_sql(
    "mart.issuer_supply_chain_exposure", "s", _SUPPLY_CHAIN_COLS, where_issuer="s.issuer_id = any(%s::text[])"
)
_ANALYST_RATINGS_BY_IDS_SQL = _module_sql(
    "mart.issuer_analyst_ratings", "r", _ANALYST_RATINGS_COLS, where_issuer="r.issuer_id = any(%s::text[])"
)


def _append_resolved_candidates(target: list[str], row: dict[str, Any]) -> None:
    for k in ("entity_id", "legacy_id", "current_ticker", "cik", "lei", "listing_id"):
        if isinstance(v := row.get(k), str) and v and v not in target:
            target.append(v)
    if isinstance(lid := row.get("listing_id"), str) and ":" in lid:
        parts = lid.split(":")
        if len(parts) >= 3 and (listing_ticker := parts[2].strip().upper()) and listing_ticker not in target:
            target.append(listing_ticker)
    if isinstance(raw_cik := row.get("cik"), str) and (clean_cik := raw_cik.strip()):
        cik_candidates: tuple[str, ...]
        if clean_cik.isdigit():
            padded = clean_cik.zfill(10)
            unpadded = padded.lstrip("0") or "0"
            cik_candidates = (
                padded,
                unpadded,
                f"issuer:cik:{padded}",
                f"company:cik:{padded}",
                f"company:cik:{unpadded}",
                f"issuer:cik:{unpadded}",
            )
        else:
            cik_candidates = (f"issuer:cik:{clean_cik}", f"company:cik:{clean_cik}")
        for cand in cik_candidates:
            if cand not in target:
                target.append(cand)
    if (v := row.get("lei")) and f"issuer:lei:{v}" not in target:
        target.append(f"issuer:lei:{v}")


def _extract_bridge_lookups(candidates: list[str]) -> tuple[list[str], list[str]]:
    ciks: list[str] = []
    tickers: list[str] = []
    for raw in candidates:
        clean = str(raw).strip()
        if not clean:
            continue
        parts = clean.lower().split(":")
        if len(parts) >= 2 and parts[-2] == "cik" and parts[-1].isdigit():
            val = parts[-1].zfill(10)
            if val not in ciks:
                ciks.append(val)
        elif clean.isdigit() and len(clean) == 10:
            if clean not in ciks:
                ciks.append(clean)
        elif ":" not in clean:
            up = clean.upper()
            if up not in tickers:
                tickers.append(up)
    return ciks, tickers


def _collect_bridge_terms(rows: list[dict[str, Any]], target: list[str]) -> list[str]:
    bridge_terms: list[str] = []
    for row in rows:
        for col in ("issuer_id", "cik", "primary_ticker"):
            raw = row.get(col)
            if isinstance(raw, str) and (clean := raw.strip()) and clean not in target:
                target.append(clean)
                if clean not in bridge_terms:
                    bridge_terms.append(clean)
    return bridge_terms


def resolve_issuer_identity_from_cursor(cur: Any, issuer_id: str) -> tuple[list[str], dict[str, str]]:
    """Resolve candidate identifiers and ``entity_id -> legacy_id`` mapping on an open cursor."""
    clean = issuer_id.strip()
    if not clean:
        return [issuer_id], {}
    out = [clean]
    legacy_by_entity: dict[str, str] = {}
    try:
        cur.execute("savepoint _issuer_cand_sp")
        cur.execute(_RESOLVE_BATCH_CANDIDATES_SQL, ([clean],))
        for row in cur.fetchall():
            _append_resolved_candidates(out, row)
            eid = row.get("entity_id")
            leg = row.get("legacy_id")
            if isinstance(eid, str) and eid and isinstance(leg, str) and leg:
                legacy_by_entity.setdefault(eid, leg)
        try:
            cur.execute("savepoint _issuer_bi_sp")
            ciks, tickers = _extract_bridge_lookups(out)
            cur.execute(_BASIC_INFO_BRIDGE_SQL, (out, ciks, ciks, tickers, tickers))
            bridge_terms = _collect_bridge_terms(cur.fetchall(), out)
            if bridge_terms:
                cur.execute(_RESOLVE_BATCH_CANDIDATES_SQL, (bridge_terms,))
                for row in cur.fetchall():
                    _append_resolved_candidates(out, row)
                    eid = row.get("entity_id")
                    leg = row.get("legacy_id")
                    if isinstance(eid, str) and eid and isinstance(leg, str) and leg:
                        legacy_by_entity.setdefault(eid, leg)
            cur.execute("release savepoint _issuer_bi_sp")
        except psycopg.Error:
            try:
                cur.execute("rollback to savepoint _issuer_bi_sp")
                cur.execute("release savepoint _issuer_bi_sp")
            except psycopg.Error:
                pass
        cur.execute("release savepoint _issuer_cand_sp")
    except psycopg.Error:
        try:
            cur.execute("rollback to savepoint _issuer_cand_sp")
            cur.execute("release savepoint _issuer_cand_sp")
        except psycopg.Error:
            pass
    return out, legacy_by_entity


def resolve_issuer_candidates_from_cursor(cur: Any, issuer_id: str) -> list[str]:
    candidates, _legacy_map = resolve_issuer_identity_from_cursor(cur, issuer_id)
    return candidates


def resolve_issuer_id_candidates_batch(
    database_url: str, issuer_ids: tuple[str, ...] | list[str]
) -> dict[str, tuple[str, ...]]:
    by_input: dict[str, list[str]] = {c: [c] for item in issuer_ids if item and (c := item.strip())}
    if not by_input:
        return {}
    for row in _query_rows(database_url, _RESOLVE_BATCH_CANDIDATES_SQL, (list(by_input),)):
        if (target := by_input.get(str(row.get("raw_q") or ""))) is not None:
            _append_resolved_candidates(target, row)
    all_cands: list[str] = []
    for vals in by_input.values():
        for v in vals:
            if v not in all_cands:
                all_cands.append(v)
    all_ciks, all_tickers = _extract_bridge_lookups(all_cands)
    try:
        bi_rows = _query_rows(
            database_url, _BASIC_INFO_BRIDGE_SQL, (all_cands, all_ciks, all_ciks, all_tickers, all_tickers)
        )
    except psycopg.ProgrammingError:
        bi_rows = []
    if bi_rows:
        bridge_to_buckets: dict[str, list[list[str]]] = {}
        for vals in by_input.values():
            val_set = set(vals)
            b_ciks, b_tickers = _extract_bridge_lookups(vals)
            cik_set, ticker_set = set(b_ciks), set(b_tickers)
            matched_rows = [
                row
                for row in bi_rows
                if row.get("issuer_id") in val_set
                or (row.get("cik") in cik_set)
                or (row.get("primary_ticker") in ticker_set)
            ]
            for term in _collect_bridge_terms(matched_rows, vals):
                bridge_to_buckets.setdefault(term, []).append(vals)
        if bridge_to_buckets:
            for row in _query_rows(database_url, _RESOLVE_BATCH_CANDIDATES_SQL, (list(bridge_to_buckets),)):
                for target in bridge_to_buckets.get(str(row.get("raw_q") or ""), ()):
                    _append_resolved_candidates(target, row)
    return {raw: tuple(vals) for raw, vals in by_input.items()}


class PostgresIssuerModuleReader:
    def __init__(self, *, database_url: str) -> None:
        self._database_url = database_url
        self._candidates_cache: dict[str, list[str]] = {}

    def seed_candidates(self, issuer_id: str, candidates: list[str] | tuple[str, ...]) -> None:
        clean = issuer_id.strip() or issuer_id
        self._candidates_cache[clean] = list(candidates)

    def _candidates(self, issuer_id: str) -> list[str]:
        clean = issuer_id.strip() or issuer_id
        if clean not in self._candidates_cache:
            resolved = resolve_issuer_id_candidates_batch(self._database_url, [clean]).get(clean)
            self._candidates_cache[clean] = list(resolved) if resolved else [clean]
        return self._candidates_cache[clean]

    def _one(self, sql: str, issuer_id: str) -> dict[str, Any] | None:
        rows = _query_rows(self._database_url, sql, (self._candidates(issuer_id),))
        return None if not rows else {**rows[0], "reason_codes": tuple(str(c) for c in rows[0]["reason_codes"] or ())}

    def supply_chain_exposure(self, issuer_id: str) -> SupplyChainExposure | None:
        return (
            None
            if (r := self._one(_SUPPLY_CHAIN_BY_IDS_SQL, issuer_id)) is None
            else SupplyChainExposure.model_validate(r)
        )

    def analyst_ratings(self, issuer_id: str) -> AnalystRatings | None:
        return (
            None
            if (r := self._one(_ANALYST_RATINGS_BY_IDS_SQL, issuer_id)) is None
            else AnalystRatings.model_validate(r)
        )
