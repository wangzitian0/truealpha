"""Materialize module-5 ETF virtual-company rows for a governed run."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from factors.base.etf_virtual_company import FundConsolidation, HoldingLine, consolidate_fund
from factors.panel import GPPE_BANKING_TCE_SPEC, GPPE_V0_SPEC
from psycopg import Connection
from truealpha_contracts.etf_virtual_company import ETF_CONSOLIDATION_V0, EtfConsolidationDefinition
from truealpha_contracts.execution import AvailabilityStatus, InputEvidenceStatus

from data_engine.datahub._helpers import gppe_branch_predicate
from data_engine.datahub.capture_core.status_dimensions import coverage_status_dimensions

_LINES_SQL = f"""
with vintage as (
    select distinct on (fund_id) fund_id, report_period, transaction_time
    from mart.fund_holdings_resolved
    where transaction_time <= %(cutoff)s
    order by fund_id, transaction_time desc, report_period desc
),
vintage_holdings as materialized (
    select row_number() over (
               order by h.fund_id, h.percent_of_net_assets desc nulls last, h.holding_name, h.listing_id, h.issuer_entity
           ) as holding_row_id,
           h.fund_id,
           coalesce(nullif(h.fund_name, ''), h.fund_id) as fund_name,
           h.report_period,
           h.transaction_time,
           h.holding_name,
           h.percent_of_net_assets,
           h.listing_id,
           coalesce(
               lpad(nullif(ltrim(ei_hold.cik, '0'), ''), 10, '0'),
               lpad(substring(h.issuer_entity from '^(?:issuer|company):cik:0*([0-9]+)$'), 10, '0')
           ) as holding_cik
    from mart.fund_holdings_resolved h
    join vintage using (fund_id, report_period, transaction_time)
    left join mart.entity_identity ei_hold on ei_hold.entity_id::text = h.issuer_entity
),
target_runs as materialized (
    select %(run_id)s::text as capture_run_id
    union
    select sh.run_id as capture_run_id
    from mart.served_head sh
    join mart.served_artifact sa on sa.artifact_key = sh.artifact_key
    where sh.run_id is not null
      and sa.served_to = 'consumers'
),
governed_runs as materialized (
    select distinct strategy_run_id
    from mart.governed_strategy_run
),
scoped_strategies as materialized (
    select b.capture_run_id,
           sr.strategy_run_id,
           sr.executed_at,
           sr.created_at,
           (g.strategy_run_id is not null) as is_governed
    from target_runs tr
    join mart.strategy_run_capture_bindings b on b.capture_run_id = tr.capture_run_id
    join mart.strategy_runs sr on sr.strategy_run_id = b.strategy_run_id
    left join governed_runs g on g.strategy_run_id = sr.strategy_run_id
),
decision_pool as materialized (
    select ss.capture_run_id,
           ss.strategy_run_id,
           ss.is_governed,
           ss.executed_at,
           ss.created_at,
           d.issuer_id,
           d.valuation_gap,
           d.availability_status,
           d.current_price_to_gross_profit,
           coalesce(m.factor_input ->> 'operating_branch', 'non_financial') as operating_branch,
           m.listing_id as raw_listing_id,
           coalesce(ei_list.listing_id, m.listing_id) as resolved_listing_id,
           coalesce(
               lpad(nullif(ltrim(ei_issuer.cik, '0'), ''), 10, '0'),
               lpad(substring(d.issuer_id from '^(?:issuer|company):cik:0*([0-9]+)$'), 10, '0')
           ) as decision_cik
    from scoped_strategies ss
    join mart.strategy_decisions d on d.strategy_run_id = ss.strategy_run_id
    left join staging.core_snapshots s on s.run_id = ss.capture_run_id
    left join staging.core_snapshot_members m on m.snapshot_id = s.snapshot_id and m.issuer_id = d.issuer_id
    left join mart.entity_identity ei_list on ei_list.entity_id::text = m.listing_id
    left join mart.entity_identity ei_issuer on ei_issuer.entity_id::text = d.issuer_id
    where d.cutoff_at <= %(cutoff)s
),
by_listing as (
    select vh.holding_row_id,
           true as matched_by_listing,
           dp.capture_run_id,
           dp.strategy_run_id,
           dp.is_governed,
           dp.executed_at,
           dp.created_at,
           dp.issuer_id,
           dp.valuation_gap,
           dp.availability_status,
           dp.current_price_to_gross_profit,
           dp.operating_branch,
           dp.raw_listing_id
    from vintage_holdings vh
    join decision_pool dp on dp.resolved_listing_id = vh.listing_id
),
by_cik as (
    select vh.holding_row_id,
           false as matched_by_listing,
           dp.capture_run_id,
           dp.strategy_run_id,
           dp.is_governed,
           dp.executed_at,
           dp.created_at,
           dp.issuer_id,
           dp.valuation_gap,
           dp.availability_status,
           dp.current_price_to_gross_profit,
           dp.operating_branch,
           dp.raw_listing_id
    from vintage_holdings vh
    join decision_pool dp on dp.decision_cik = vh.holding_cik
    where vh.holding_cik is not null
      and dp.decision_cik is not null
      and (dp.resolved_listing_id is null or vh.listing_id is null or dp.resolved_listing_id <> vh.listing_id)
),
matched_candidates as (
    select * from by_listing
    union all
    select * from by_cik
),
winning_match as materialized (
    select distinct on (mc.holding_row_id)
           mc.holding_row_id,
           mc.capture_run_id,
           mc.issuer_id,
           mc.operating_branch,
           mc.valuation_gap,
           mc.availability_status,
           mc.current_price_to_gross_profit
    from matched_candidates mc
    order by mc.holding_row_id,
             (mc.capture_run_id = %(run_id)s) desc,
             mc.matched_by_listing desc,
             (mc.valuation_gap is not null) desc,
             mc.is_governed desc,
             mc.executed_at desc,
             mc.created_at desc,
             mc.strategy_run_id desc,
             mc.raw_listing_id nulls last
),
winning_keys as materialized (
    select distinct capture_run_id, issuer_id, operating_branch
    from winning_match
),
winning_metrics as materialized (
    select wk.capture_run_id,
           wk.issuer_id,
           wk.operating_branch,
           mnv.confidence,
           pg_n.confidence as pg_confidence,
           ps_n.confidence as ps_confidence,
           mnv.value as gppe,
           rev_n.value as revenue,
           gp_n.value as gross_profit,
           emp_n.value as employees
    from winning_keys wk
    left join lateral (
        select mnv.confidence, mnv.value
        from mart.metric_node_values mnv
        where mnv.run_id = wk.capture_run_id
          and mnv.issuer_id = wk.issuer_id
          and mnv.availability_status in ('available', 'low_confidence')
          and mnv.value is not null
          and {gppe_branch_predicate("mnv", "wk", bank_param="%(bank_key)s", base_param="%(base_key)s")}
        order by (mnv.node_key = %(bank_key)s) desc, mnv.period desc
        limit 1
    ) mnv on true
    left join lateral (
        select m.confidence from mart.metric_node_values m
        where m.run_id = wk.capture_run_id
          and m.issuer_id = wk.issuer_id
          and m.node_key = 'price_to_gross_profit'
          and m.availability_status in ('available', 'low_confidence')
        order by m.period desc limit 1
    ) pg_n on true
    left join lateral (
        select m.confidence from mart.metric_node_values m
        where m.run_id = wk.capture_run_id
          and m.issuer_id = wk.issuer_id
          and m.node_key = 'price_to_sales'
          and m.availability_status in ('available', 'low_confidence')
        order by m.period desc limit 1
    ) ps_n on true
    left join lateral (
        select m.value from mart.metric_node_values m
        where m.run_id = wk.capture_run_id and m.issuer_id = wk.issuer_id and m.node_key = 'revenue'
        order by m.period desc limit 1
    ) rev_n on true
    left join lateral (
        select m.value from mart.metric_node_values m
        where m.run_id = wk.capture_run_id and m.issuer_id = wk.issuer_id and m.node_key = 'gross_profit'
        order by m.period desc limit 1
    ) gp_n on true
    left join lateral (
        select m.value from mart.metric_node_values m
        where m.run_id = wk.capture_run_id and m.issuer_id = wk.issuer_id and m.node_key = 'employees_total'
        order by m.period desc limit 1
    ) emp_n on true
)
select vh.fund_id,
       vh.fund_name,
       vh.report_period,
       vh.transaction_time,
       vh.holding_name,
       vh.percent_of_net_assets,
       vh.listing_id,
       core.valuation_gap,
       core.availability,
       core.confidence,
       core.availability_status,
       core.revenue,
       core.gross_profit,
       core.employees,
       core.gppe,
       core.valuation_basis
from vintage_holdings vh
left join (
    select wm.holding_row_id,
           wm.valuation_gap,
           case when wm.availability_status = 'available' then 'available' else 'unavailable' end as availability,
           case
               when wm.current_price_to_gross_profit is not null
                   then coalesce(mnv.confidence, mnv.pg_confidence)
               when wm.valuation_gap is not null
                   then coalesce(mnv.ps_confidence, nullif(mnv.confidence, 0))
               else mnv.confidence
           end as confidence,
           wm.availability_status,
           mnv.revenue,
           mnv.gross_profit,
           mnv.employees,
           mnv.gppe,
           case
               when wm.current_price_to_gross_profit is not null then 'price_to_gross_profit'
               when wm.valuation_gap is not null then 'price_to_sales'
           end as valuation_basis
    from winning_match wm
    left join winning_metrics mnv
      on mnv.capture_run_id = wm.capture_run_id
     and mnv.issuer_id = wm.issuer_id
     and mnv.operating_branch = wm.operating_branch
) core on core.holding_row_id = vh.holding_row_id
order by vh.fund_id, vh.percent_of_net_assets desc nulls last, vh.holding_name
"""


@dataclass(frozen=True)
class FundVintage:
    fund_id: str
    fund_name: str
    report_period: Any
    transaction_time: datetime
    lines: tuple[HoldingLine, ...]
    valuation_basis: str | None = None


def load_fund_vintages(connection: Connection[Any], *, run_id: str, cutoff: datetime) -> tuple[FundVintage, ...]:
    rows = connection.execute(
        _LINES_SQL,
        {
            "run_id": run_id,
            "cutoff": cutoff,
            "bank_key": GPPE_BANKING_TCE_SPEC.root,
            "base_key": GPPE_V0_SPEC.root,
        },
    ).fetchall()
    by_fund: dict[str, list[Any]] = {}
    meta: dict[str, tuple[str, Any, datetime]] = {}
    for fund_id, fund_name, report_period, transaction_time, *rest in rows:
        meta.setdefault(str(fund_id), (str(fund_name), report_period, transaction_time))
        by_fund.setdefault(str(fund_id), []).append(rest)
    vintages = []
    for fund_id, line_rows in by_fund.items():
        fund_name, report_period, transaction_time = meta[fund_id]
        bases = {str(row[-1]) for row in line_rows if row[-1] is not None}
        if len(bases) > 1:
            raise ValueError(f"{fund_id}: valued lines of run {run_id} mix valuation bases {sorted(bases)}")
        lines = tuple(
            HoldingLine(
                holding_name=str(holding_name),
                weight=weight,
                listing_id=None if listing_id is None else str(listing_id),
                valuation_gap=valuation_gap,
                availability=None if availability is None else str(availability),
                confidence=confidence,
                availability_status=None if availability_status is None else str(availability_status),
                revenue=revenue,
                gross_profit=gross_profit,
                employees=employees,
                gppe=gppe,
                valuation_basis=None if _valuation_basis is None else str(_valuation_basis),
            )
            for (
                holding_name,
                weight,
                listing_id,
                valuation_gap,
                availability,
                confidence,
                availability_status,
                revenue,
                gross_profit,
                employees,
                gppe,
                _valuation_basis,
            ) in line_rows
        )
        vintages.append(
            FundVintage(
                fund_id=fund_id,
                fund_name=fund_name,
                report_period=report_period,
                transaction_time=transaction_time,
                lines=lines,
                valuation_basis=next(iter(bases), None),
            )
        )
    return tuple(vintages)


def _status_dimensions(
    consolidation: FundConsolidation,
) -> tuple[AvailabilityStatus, InputEvidenceStatus]:
    return coverage_status_dimensions(
        value_present=consolidation.result.value is not None,
        confidence=consolidation.result.confidence,
        fully_evidenced=consolidation.valued_weight >= consolidation.total_weight,
    )


def materialize_fund_consolidation(
    connection: Connection[Any],
    *,
    run_id: str,
    cutoff: datetime,
    definition: EtfConsolidationDefinition = ETF_CONSOLIDATION_V0,
) -> tuple[FundConsolidation, ...]:
    written: list[FundConsolidation] = []
    for vintage in load_fund_vintages(connection, run_id=run_id, cutoff=cutoff):
        consolidation = consolidate_fund(vintage.lines, fund_id=vintage.fund_id, as_of=cutoff, definition=definition)
        availability, evidence = _status_dimensions(consolidation)
        val_basis = None if consolidation.result.value is None else vintage.valuation_basis
        connection.execute(
            """
            insert into mart.fund_virtual_company
                (run_id, fund_id, fund_name, report_period, transaction_time, cutoff,
                 definition_version, definition_sha256, weighted_valuation_gap,
                 total_weight_pct, resolved_weight_pct, valued_weight_pct,
                 lines, valued_lines, confidence, reason_codes,
                 availability_status, source_evidence_status, valuation_basis,
                 virtual_revenue, virtual_gross_profit, virtual_employees, virtual_gppe)
            values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            on conflict (run_id, fund_id) do update set
                fund_name = excluded.fund_name,
                report_period = excluded.report_period,
                transaction_time = excluded.transaction_time,
                cutoff = excluded.cutoff,
                definition_version = excluded.definition_version,
                definition_sha256 = excluded.definition_sha256,
                weighted_valuation_gap = excluded.weighted_valuation_gap,
                total_weight_pct = excluded.total_weight_pct,
                resolved_weight_pct = excluded.resolved_weight_pct,
                valued_weight_pct = excluded.valued_weight_pct,
                lines = excluded.lines,
                valued_lines = excluded.valued_lines,
                confidence = excluded.confidence,
                reason_codes = excluded.reason_codes,
                availability_status = excluded.availability_status,
                source_evidence_status = excluded.source_evidence_status,
                valuation_basis = excluded.valuation_basis,
                virtual_revenue = excluded.virtual_revenue,
                virtual_gross_profit = excluded.virtual_gross_profit,
                virtual_employees = excluded.virtual_employees,
                virtual_gppe = excluded.virtual_gppe
            """,
            (
                run_id,
                vintage.fund_id,
                vintage.fund_name,
                vintage.report_period,
                vintage.transaction_time,
                cutoff,
                definition.factor_version,
                definition.content_sha256,
                consolidation.result.value,
                consolidation.total_weight,
                consolidation.resolved_weight,
                consolidation.valued_weight,
                consolidation.lines,
                consolidation.valued_lines,
                consolidation.result.confidence,
                list(consolidation.result.flags),
                availability.value,
                evidence.value,
                val_basis,
                consolidation.virtual_revenue,
                consolidation.virtual_gross_profit,
                consolidation.virtual_employees,
                consolidation.virtual_gppe,
            ),
        )
        written.append(consolidation)
    return tuple(written)


def summary_line(consolidations: tuple[FundConsolidation, ...]) -> str:
    if not consolidations:
        return "fund consolidation: no fund has a holdings vintage at this cutoff"
    parts = [
        f"{c.fund_id}={'refused' if c.result.value is None else f'{c.result.value:.4f}'}"
        f" (valued {c.valued_weight:.2f}/{c.resolved_weight:.2f}/{c.total_weight:.2f}%)"
        for c in consolidations
    ]
    return "fund consolidation: " + "; ".join(parts)
