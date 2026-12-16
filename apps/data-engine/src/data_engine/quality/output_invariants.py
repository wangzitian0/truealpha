"""Validate materialized mart output invariants against SQL predicates (#581)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from factors.panel import (
    GPPE_BANKING_TCE_SPEC,
    GPPE_V0_SPEC,
    PANEL_METRICS,
    PUBLISHED_COLUMNS,
    IssuerClass,
    SignPolicy,
    ratio_operands_of,
)
from infra2_sdk.storage import Postgres
from truealpha_contracts import reconciliation_policies
from truealpha_contracts.environment_contract import EnvironmentContract, load_environment_contract
from truealpha_contracts.strategy import load_live_strategy_definition
from truealpha_contracts.universes import id_prefix_like, universes_with_role

from data_engine.config import settings

SERVED_UNIVERSE_LIKES = tuple(id_prefix_like(k) for k in universes_with_role("strategy"))
_SERVED_UNIVERSE_SQL = " or ".join(f"universe_id like '{p}'" for p in SERVED_UNIVERSE_LIKES)
_MAX_INPUT_AGE_DAYS = load_live_strategy_definition().eligibility.maximum_input_age_days
_BASE_GPPE_NODE = GPPE_V0_SPEC.root
_BANK_GPPE_NODE = GPPE_BANKING_TCE_SPEC.root

GOVERNED_HEADS = f"""
    select run_id from mart.served_head
    where factor_id = 'gross_profit_per_employee'
      and run_id is not null
      and ({_SERVED_UNIVERSE_SQL})
"""

DASHBOARD_STRATEGY = "large_model_value_v0"
LATEST_STRATEGY_RUNS = f"""
    select r.strategy_run_id
    from mart.strategy_runs r
    where r.strategy_key = '{DASHBOARD_STRATEGY}'
      and exists (select 1 from mart.governed_strategy_run g
                  where g.strategy_run_id = r.strategy_run_id)
"""


def _expected_inputs() -> tuple[tuple[str, str], ...]:
    from factors.composite import strategy_evaluator
    from factors.panel import definition_pins

    definition = load_live_strategy_definition()
    peg_keys = set(strategy_evaluator._input_keys("peg"))
    return tuple(
        sorted(
            (key, issuer_class.value)
            for issuer_class in (IssuerClass(name) for name in definition_pins(definition))
            for key in strategy_evaluator.required_input_keys(definition, issuer_class) | peg_keys
        )
    )


def _primary_market_price_parser() -> str:
    from data_engine.datahub.capture_core.source_registrations import registration_for

    return registration_for("market-price").origins[0].parser_versions[-1].split(":")[0]


def _market_price_parser_ranks() -> tuple[tuple[str, int], ...]:
    from data_engine.datahub.capture_core.source_registrations import SOURCE_BY_PARSER, registration_for

    market = {origin.origin_id for origin in registration_for("market-price").origins}
    priority = reconciliation_policies.RECONCILIATION_POLICY.source_priority
    ranks: dict[str, int] = {}
    for vintage, (source_id, origin_id, _value_key) in SOURCE_BY_PARSER.items():
        if origin_id in market and source_id in priority:
            family, rank = vintage.split(":")[0], priority.index(source_id)
            ranks[family] = min(rank, ranks.get(family, rank))
    return tuple(sorted(ranks.items(), key=lambda item: (item[1], item[0])))


EXPECTED_INPUTS = _expected_inputs()
PRIMARY_MARKET_PRICE_PARSER = _primary_market_price_parser()
MARKET_PRICE_PARSER_RANKS = _market_price_parser_ranks()


@dataclass(frozen=True)
class Invariant:
    id: str
    claim: str
    violations: str
    population: str
    signals: str | None = None
    kind: Literal["critical", "fact"] = "critical"
    requires_table: str | None = None


@dataclass(frozen=True)
class InvariantResult:
    invariant_id: str
    kind: Literal["critical", "fact"]
    population: int
    violation_count: int
    deferred: bool = False
    sample_rows: tuple[list[str], ...] = ()


SIGN_POLICY_TABLE = "mart.metric_node_values"


def _classes(values: set[IssuerClass]) -> str:
    return ", ".join(f"'{value}'" for value in sorted(member.value for member in values))


def _sign_policy_queries(table: str = SIGN_POLICY_TABLE) -> tuple[str, str | None]:
    columns = PUBLISHED_COLUMNS[table]
    judged: dict[str, str] = {}
    for column, node_key in sorted(columns.items()):
        judged.setdefault(node_key, column)
    violations: list[str] = []
    signals: list[str] = []

    def select(
        column: str,
        node_key: str,
        predicate: str,
        why: str,
        *,
        extra_join: str = "",
        published: bool = True,
    ) -> str:
        node = PANEL_METRICS[node_key]
        scope = " and mv.value is not null" if published else ""
        return (
            f"select cil.listing_id, cil.operating_branch, '{column}' as published_column, "
            f"'{node.key}:{node.node_id}' as node, coalesce(mv.value::text, 'null') as value, '{why}' as policy "
            f"from {table} mv "
            f"join mart.capture_issuer_lineage cil using (run_id, issuer_id)"
            f"{extra_join} "
            f"where mv.run_id in ({GOVERNED_HEADS}) and mv.node_key = '{node_key}' "
            f"and mv.availability_status <> 'not_applicable'{scope} and ({predicate})"
        )

    for column, node_key in sorted(columns.items()):
        first = judged[node_key]
        if column != first:
            continue
        node = PANEL_METRICS[node_key]
        by_policy = {
            policy: {c for c, declared in node.sign_policy.items() if declared is policy} for policy in SignPolicy
        }
        violations.append(
            select(
                column,
                node_key,
                f"cil.operating_branch not in ({_classes(set(node.sign_policy))})",
                "no policy for this class",
            )
        )
        forbidden = by_policy[SignPolicy.MUST_BE_NON_NEGATIVE]
        if forbidden:
            violations.append(
                select(
                    column,
                    node_key,
                    f"mv.value < 0 and cil.operating_branch in ({_classes(forbidden)})",
                    SignPolicy.MUST_BE_NON_NEGATIVE.value,
                )
            )
        signalled = by_policy[SignPolicy.SIGN_IS_SIGNAL]
        if signalled:
            signals.append(
                select(
                    column,
                    node_key,
                    f"mv.value < 0 and cil.operating_branch in ({_classes(signalled)})",
                    SignPolicy.SIGN_IS_SIGNAL.value,
                )
            )
    for spec in PANEL_METRICS.values():
        if spec.key not in judged:
            continue
        pair = ratio_operands_of(spec)
        if pair is None:
            continue
        numerator, denominator = pair
        if numerator not in judged or denominator not in PANEL_METRICS:
            continue
        classes = {
            issuer_class
            for issuer_class in spec.applicability
            if PANEL_METRICS[denominator].sign_policy.get(issuer_class) is SignPolicy.MUST_BE_NON_NEGATIVE
        }
        if classes:
            output_column, numerator_column = judged[spec.key], judged[numerator]
            violations.append(
                select(
                    output_column,
                    spec.key,
                    f"cil.operating_branch in ({_classes(classes)}) and (num.value is null "
                    f"or sign(mv.value) <> sign(num.value))",
                    f"sign of {numerator_column} over non-negative {denominator}",
                    extra_join=(
                        f" left join {table} num on num.run_id = mv.run_id and num.issuer_id = mv.issuer_id "
                        f"and num.node_key = '{numerator}' and num.availability_status <> 'not_applicable'"
                    ),
                )
            )
    return "\n union all\n".join(violations), ("\n union all\n".join(signals) if signals else None)


_SIGN_VIOLATIONS, _SIGN_SIGNALS = _sign_policy_queries()

_FUSION_CTES = """
    selected as (
        select s.run_id, sel.observation_id
        from mart.served_head head
        join staging.core_snapshots s
          on s.run_id = head.run_id
         and s.universe_id = head.universe_id
         and s.universe_version = head.universe_version
        cross join lateral jsonb_array_elements(s.payload->'members') member
        cross join lateral jsonb_array_elements_text(member->'observation_ids') sel(observation_id)
        where head.factor_id = 'gross_profit_per_employee'
          and head.run_id is not null
    ), selected_obligations as (
        select distinct uo.capture_obligation_id
        from selected s
        join staging.capture_observation_obligations uo on uo.observation_id = s.observation_id
    ), contested as (
        select uo.capture_obligation_id
        from selected_obligations so
        join staging.capture_observation_obligations uo on uo.capture_obligation_id = so.capture_obligation_id
        join staging.capture_normalized_observations o on o.observation_id = uo.observation_id
        group by uo.capture_obligation_id
        having count(distinct split_part(o.parser_version, ':', 1)) > 1
    )
"""

_SCHEDULED_HEADS_CTE = """
    with heads as (
        select h.universe_id, coalesce(h.run_id, h.head_run_id) as run_id
        from mart.served_head h
        where h.factor_id = 'gross_profit_per_employee'
          and __HEAD_IS_SCHEDULED__
    )
"""

_TEMPLATES: tuple[Invariant, ...] = (
    Invariant(
        id="node-sign-policy",
        kind="critical",
        claim=(
            "a published value respects the sign policy its metric-forest node declares for the "
            "issuer's class — the definition says what a negative number means, and this asserts "
            "exactly that (init.md rule 17, #528)"
        ),
        violations=_SIGN_VIOLATIONS,
        population=f"select count(*) from {SIGN_POLICY_TABLE} where run_id in ({GOVERNED_HEADS})",
        signals=_SIGN_SIGNALS,
    ),
    Invariant(
        id="available-means-a-value",
        kind="critical",
        claim=(
            "a cell marked `available` carries a value and a non-zero confidence — "
            "'available with nothing in it' is a contradiction, not a state"
        ),
        violations=f"""
            select cil.listing_id, mv.availability_status as availability,
                   coalesce(mv.value::text, 'null') as gppe, mv.confidence::text
            from mart.metric_node_values mv
            left join mart.capture_issuer_lineage cil using (run_id, issuer_id)
            where mv.run_id in ({GOVERNED_HEADS})
              and mv.node_key in ('{_BASE_GPPE_NODE}', '{_BANK_GPPE_NODE}')
              and mv.availability_status = 'available'
              and (mv.value is null or mv.confidence = 0)
        """,
        population=f"""
            select count(*) from mart.metric_node_values
            where run_id in ({GOVERNED_HEADS})
              and node_key in ('{_BASE_GPPE_NODE}', '{_BANK_GPPE_NODE}')
              and availability_status = 'available'
        """,
    ),
    Invariant(
        id="unavailable-means-a-reason",
        kind="critical",
        claim=(
            "an `unavailable` or `not_applicable` node value of a scheduled head names a reason — "
            "a reader cannot act on an absence that has no cause (#1804)"
        ),
        violations=f"""
            {_SCHEDULED_HEADS_CTE}
            select heads.universe_id, mv.run_id, mv.issuer_id, mv.node_key, mv.availability_status
            from heads
            join mart.metric_node_values mv on mv.run_id = heads.run_id
            where mv.availability_status in ('unavailable', 'not_applicable')
              and cardinality(mv.reason_codes) = 0
            order by 1, 2, 3, 4
        """,
        population=f"""
            {_SCHEDULED_HEADS_CTE}
            select count(*)
            from heads
            join mart.metric_node_values mv on mv.run_id = heads.run_id
            where mv.availability_status in ('unavailable', 'not_applicable')
        """,
    ),
    Invariant(
        id="selected-weights-close",
        kind="critical",
        claim="the selected positions of a strategy run sum to a whole portfolio",
        violations=f"""
            select strategy_run_id, round(sum(target_weight), 6)::text as total, count(*)::text as selected
            from mart.strategy_decisions
            where strategy_run_id in ({LATEST_STRATEGY_RUNS}) and outcome = 'selected'
            group by strategy_run_id
            having abs(sum(target_weight) - 1) > 0.000001
        """,
        population=f"""
            select count(*) from mart.strategy_decisions
            where strategy_run_id in ({LATEST_STRATEGY_RUNS}) and outcome = 'selected'
        """,
    ),
    Invariant(
        id="every-consumed-input-is-populated",
        kind="fact",
        claim=(
            "an input key the strategy consumes must be written for at least one issuer at "
            "the latest cutoff — a key that is declared, permitted by the 0039 CHECK and "
            "written for NOBODY is a wiring gap, and it publishes as a missing factor rather "
            "than an error (#284)"
        ),
        violations="""
            with expected(input_key, issuer_class) as (values __EXPECTED_VALUES__
            ), latest as (
                select max(cutoff_at) as cutoff_at from staging.strategy_backtest_inputs
            ), present as (
                select distinct cil.operating_branch as issuer_class from mart.capture_issuer_lineage cil
                where cil.cutoff = (select cutoff_at from latest)
            )
            select distinct expected.input_key, (select cutoff_at from latest)::text as cutoff_at
            from expected
            where exists (select 1 from latest where cutoff_at is not null)
              and (expected.issuer_class in (select issuer_class from present)
                   or not exists (select 1 from present))
              and not exists (
                select 1 from staging.strategy_backtest_inputs i
                where i.input_key = expected.input_key
                  and i.cutoff_at = (select cutoff_at from latest)
              )
        """,
        population="""
            select count(distinct input_key) from staging.strategy_backtest_inputs
            where cutoff_at = (select max(cutoff_at) from staging.strategy_backtest_inputs)
        """,
    ),
    Invariant(
        id="fusion-selects-by-priority-not-recency",
        kind="critical",
        claim=(
            "where two sources assert the same obligation, the snapshot selected the "
            "highest-priority source -- never whichever published later (init.md rule 12)"
        ),
        violations=f"""
            with ranks(family, rank) as (values __MARKET_PRICE_PARSER_RANKS__),
            {_FUSION_CTES}
            select selected.run_id, o.semantic_type, split_part(o.parser_version, ':', 1) as selected_parser
            from selected
            join staging.capture_normalized_observations o on o.observation_id = selected.observation_id
            join staging.capture_observation_payloads p on p.observation_id = o.observation_id
            join staging.capture_observation_obligations uo on uo.observation_id = o.observation_id
            join contested on contested.capture_obligation_id = uo.capture_obligation_id
            left join ranks selected_rank on selected_rank.family = split_part(o.parser_version, ':', 1)
            where o.semantic_type = 'market-price'
              and split_part(o.parser_version, ':', 1) <> '{{PRIMARY_MARKET_PRICE_PARSER}}'
              and (
                  selected_rank.rank is null
                  or p.normalized_payload ->> 'served_by_failover' is null
                  or exists (
                      select 1
                      from staging.capture_observation_obligations peer_link
                      join staging.capture_normalized_observations peer
                        on peer.observation_id = peer_link.observation_id
                      join ranks peer_rank on peer_rank.family = split_part(peer.parser_version, ':', 1)
                      where peer_link.capture_obligation_id = uo.capture_obligation_id
                        and peer_rank.rank < selected_rank.rank
                        and (peer.knowable_at at time zone 'UTC')::date = (o.knowable_at at time zone 'UTC')::date
                  )
              )
        """,
        population=f"""
            with {_FUSION_CTES}
            select count(*)
            from selected
            join staging.capture_observation_obligations uo on uo.observation_id = selected.observation_id
            join contested on contested.capture_obligation_id = uo.capture_obligation_id
        """,
    ),
    Invariant(
        id="extraction-citations-resolve",
        kind="critical",
        claim=(
            "every issuer headcount fact must carry an 18-digit SEC accession and a filing knowable_at, "
            "and a 10k-extraction citation must resolve to captured bytes in raw.fetches (#1295, #735, #70)"
        ),
        violations="""
            with eligible as (
                select distinct g.cik
                from staging.issuer_headcount_facts g
                where g.source in ('10k-extraction', 'manual-review', 'manual-reviewed', 'sec-10k-regex-v1')
                  and (
                      substring(g.evidence_ref from 'accession=([0-9]{18}|[0-9]{10}-[0-9]{2}-[0-9]{6})') is not null
                      or (
                          g.source = '10k-extraction'
                          and substring(g.evidence_ref from 'accession=([0-9]{4}-[0-9]{2}-[0-9]{6})') is not null
                      )
                  )
                  and substring(g.evidence_ref from 'filed=([0-9]{4}-[0-9]{2}-[0-9]{2})') is not null
                  and g.knowable_at <> '2026-01-01T00:00:00Z'::timestamptz
                  and (g.knowable_at at time zone 'UTC')::date
                      = substring(g.evidence_ref from 'filed=([0-9]{4}-[0-9]{2}-[0-9]{2})')::date
                  and (
                      g.source <> '10k-extraction'
                      or (
                          substring(g.evidence_ref from 'raw=raw\\.fetches:([0-9]+)') is not null
                          and exists (
                              select 1 from raw.fetches r
                              where r.id = substring(g.evidence_ref from 'raw=raw\\.fetches:([0-9]+)')::bigint
                          )
                      )
                  )
            )
            select
                f.id::text,
                f.cik::text,
                f.source,
                coalesce(
                    substring(f.evidence_ref from 'accession=([0-9]{18}|[0-9]{10}-[0-9]{2}-[0-9]{6}|[0-9]{4}-[0-9]{2}-[0-9]{6})'),
                    'missing-accession'
                ) as cited_accession,
                coalesce(substring(f.evidence_ref from 'raw=raw\\.fetches:([0-9]+)'), 'none') as cited_raw_id
            from staging.issuer_headcount_facts f
            where (
                f.source = 'curated-10k-2025'
                or (
                    substring(f.evidence_ref from 'accession=([0-9]{18}|[0-9]{10}-[0-9]{2}-[0-9]{6})') is null
                    and not (
                        f.source = '10k-extraction'
                        and substring(f.evidence_ref from 'accession=([0-9]{4}-[0-9]{2}-[0-9]{6})') is not null
                    )
                )
                or substring(f.evidence_ref from 'filed=([0-9]{4}-[0-9]{2}-[0-9]{2})') is null
                or f.knowable_at = '2026-01-01T00:00:00Z'::timestamptz
                or (f.knowable_at at time zone 'UTC')::date
                   <> substring(f.evidence_ref from 'filed=([0-9]{4}-[0-9]{2}-[0-9]{2})')::date
                or (
                    f.source = '10k-extraction'
                    and (
                        substring(f.evidence_ref from 'raw=raw\\.fetches:([0-9]+)') is null
                        or not exists (
                            select 1 from raw.fetches r
                            where r.id = substring(f.evidence_ref from 'raw=raw\\.fetches:([0-9]+)')::bigint
                        )
                    )
                )
            )
            and not (
                (
                    f.source = 'curated-10k-2025'
                    or f.knowable_at = '2026-01-01T00:00:00Z'::timestamptz
                    or f.evidence_ref like '%#70 supersedes%'
                )
                and exists (select 1 from eligible e where e.cik = f.cik)
            )
        """,
        population="select count(*) from staging.issuer_headcount_facts",
    ),
    Invariant(
        id="revenue-period-is-recent",
        kind="fact",
        claim=(
            f"each available core result of a scheduled governed head has a revenue period that ends at most "
            f"{_MAX_INPUT_AGE_DAYS} days before the cutoff of its run, and each such head states a revenue "
            "period in at least one of its results — an older period is a stale figure that the head serves as "
            "a current one, and a head with no stated period has an unknown age (#1457, #1519)"
        ),
        violations=f"""
            {_SCHEDULED_HEADS_CTE},
            served as (
                select distinct on (heads.universe_id, cil.run_id, cil.issuer_id)
                       heads.universe_id, cil.run_id, cil.issuer_id, cil.revenue_period_end,
                       (cil.cutoff at time zone 'UTC')::date as cutoff
                from heads
                join mart.capture_issuer_lineage cil on cil.run_id = heads.run_id
                join mart.metric_node_values mv
                  on mv.run_id = cil.run_id
                 and mv.issuer_id = cil.issuer_id
                 and ((cil.operating_branch = 'financial' and mv.node_key = '{_BANK_GPPE_NODE}')
                      or mv.node_key = '{_BASE_GPPE_NODE}')
                where mv.availability_status = 'available'
                order by heads.universe_id, cil.run_id, cil.issuer_id, (mv.node_key = '{_BANK_GPPE_NODE}') desc
            )
            select universe_id, run_id, issuer_id, revenue_period_end::text, cutoff::text
            from served
            where revenue_period_end < (cutoff - interval '{_MAX_INPUT_AGE_DAYS} days')::date
            union all
            select distinct universe_id, run_id, 'no-result-states-a-revenue-period', '-', '-'
            from served head_rows
            where not exists (
                select 1 from served dated
                where dated.run_id = head_rows.run_id and dated.revenue_period_end is not null
            )
            order by 1, 2, 3
        """,
        population=f"""
            with per_issuer as (
                select distinct on (cil.run_id, cil.issuer_id) cil.run_id, cil.issuer_id
                from mart.served_head h
                join mart.capture_issuer_lineage cil on cil.run_id = coalesce(h.run_id, h.head_run_id)
                join mart.metric_node_values mv
                  on mv.run_id = cil.run_id
                 and mv.issuer_id = cil.issuer_id
                 and ((cil.operating_branch = 'financial' and mv.node_key = '{_BANK_GPPE_NODE}')
                      or mv.node_key = '{_BASE_GPPE_NODE}')
                where h.factor_id = 'gross_profit_per_employee'
                  and __HEAD_IS_SCHEDULED__
                  and mv.availability_status = 'available'
                  and cil.revenue_period_end is not null
                order by cil.run_id, cil.issuer_id, (mv.node_key = '{_BANK_GPPE_NODE}') desc
            )
            select count(*) from per_issuer
        """,
    ),
    Invariant(
        id="governed-entities-resolve-display-name",
        kind="critical",
        claim=(
            "every issuer in an active governed head resolves to a human-readable company name in "
            "mart.entity_display_resolution, never NULL, its raw issuer_id, or its bare ticker (#1517)"
        ),
        violations=f"""
            {_SCHEDULED_HEADS_CTE},
            members as (
                select distinct heads.universe_id, cil.run_id, cil.issuer_id
                from heads
                join mart.capture_issuer_lineage cil on cil.run_id = heads.run_id
            )
            select m.universe_id, m.run_id, m.issuer_id, coalesce(d.display_name, 'NULL')
            from members m
            left join mart.entity_display_resolution d on d.issuer_id = m.issuer_id
            where nullif(btrim(d.display_name), '') is null
               or lower(btrim(d.display_name)) = lower(btrim(m.issuer_id))
               or lower(btrim(d.display_name)) = lower(btrim(coalesce(d.ticker, '')))
            order by 1, 2, 3
        """,
        population="""
            select count(distinct (cil.run_id, cil.issuer_id))
            from mart.served_head h
            join mart.capture_issuer_lineage cil on cil.run_id = coalesce(h.run_id, h.head_run_id)
            where h.factor_id = 'gross_profit_per_employee'
              and __HEAD_IS_SCHEDULED__
        """,
    ),
    Invariant(
        id="entity-identity-unique-per-entity",
        kind="critical",
        claim="mart.entity_identity returns at most one row per entity_id — duplicate rows fan out every downstream join (#1641)",
        violations="""
            select entity_id::text, count(*)::text as row_count
            from mart.entity_identity
            group by entity_id
            having count(*) > 1
            order by 1
        """,
        population="select count(*) from mart.entity_identity",
    ),
    Invariant(
        id="listing-names-one-issuer-and-one-instrument",
        kind="critical",
        claim=(
            "a listing has one instrument and one issuer — two universes that spell one listing in "
            "two ways resolve to the same entities, or a run of one refuses the rows of the other (#1798)"
        ),
        violations="""
            with listed as (
                select relation.to_entity_id as listing_id, relation.from_entity_id as claimant_id,
                       staging.entity_survivor(relation.from_entity_id, 'infinity'::timestamptz) as instrument_id
                from staging.entity_relations relation
                where relation.relation_type = 'listed_as'
                  and not exists (select 1 from staging.entity_retractions retraction
                                  where retraction.relation_id = relation.relation_id)
            ),
            issuing as (
                select listed.listing_id,
                       staging.entity_survivor(relation.from_entity_id, 'infinity'::timestamptz) as issuer_id
                from listed
                join staging.entity_relations relation
                  on relation.relation_type = 'issues'
                 and relation.to_entity_id in (listed.claimant_id, listed.instrument_id)
                where not exists (select 1 from staging.entity_retractions retraction
                                  where retraction.relation_id = relation.relation_id)
            )
            select listed.listing_id::text, count(distinct listed.instrument_id)::text as instruments,
                   count(distinct issuing.issuer_id)::text as issuers
            from listed
            left join issuing using (listing_id)
            group by listed.listing_id
            having count(distinct listed.instrument_id) > 1 or count(distinct issuing.issuer_id) > 1
            order by 1
        """,
        population="""
            with listed as (
                select relation.to_entity_id as listing_id, relation.from_entity_id as claimant_id,
                       staging.entity_survivor(relation.from_entity_id, 'infinity'::timestamptz) as instrument_id
                from staging.entity_relations relation
                where relation.relation_type = 'listed_as'
                  and not exists (select 1 from staging.entity_retractions retraction
                                  where retraction.relation_id = relation.relation_id)
            )
            select count(distinct listing_id) from listed
        """,
    ),
    Invariant(
        id="fund-virtual-company-weights-conserved",
        kind="critical",
        claim="every mart.fund_virtual_company row conserves portfolio weight (0 <= valued_weight_pct <= resolved_weight_pct <= total_weight_pct <= 105) (#1641)",
        violations="""
            select run_id, fund_id, total_weight_pct::text, resolved_weight_pct::text, valued_weight_pct::text
            from mart.fund_virtual_company
            where total_weight_pct < 0
               or total_weight_pct > 105
               or resolved_weight_pct < 0
               or resolved_weight_pct > total_weight_pct
               or valued_weight_pct < 0
               or valued_weight_pct > resolved_weight_pct
            order by 1, 2
        """,
        population="select count(*) from mart.fund_virtual_company",
    ),
    Invariant(
        id="fund-virtual-company-nonzero-confidence",
        kind="critical",
        claim=(
            "every populated mart.fund_virtual_company row on a scheduled head "
            "(valued_weight_pct >= 50 or availability_status = 'available') has confidence > 0 (#2010)"
        ),
        violations=f"""
            {_SCHEDULED_HEADS_CTE}
            select mart.fund_virtual_company.run_id,
                   mart.fund_virtual_company.fund_id,
                   mart.fund_virtual_company.availability_status,
                   mart.fund_virtual_company.valued_weight_pct::text,
                   mart.fund_virtual_company.confidence::text
            from mart.fund_virtual_company
            join heads on heads.run_id = mart.fund_virtual_company.run_id
            where (mart.fund_virtual_company.valued_weight_pct >= 50
                   or mart.fund_virtual_company.availability_status = 'available')
              and (mart.fund_virtual_company.confidence is null or mart.fund_virtual_company.confidence <= 0)
            order by 1, 2
        """,
        population=f"""
            {_SCHEDULED_HEADS_CTE}
            select count(*)
            from mart.fund_virtual_company
            join heads on heads.run_id = mart.fund_virtual_company.run_id
            where mart.fund_virtual_company.valued_weight_pct >= 50
               or mart.fund_virtual_company.availability_status = 'available'
        """,
    ),
    Invariant(
        id="ledger-runs-in-dagster",
        kind="fact",
        requires_table="dagster.runs",
        claim=(
            "every Dagster-scoped staging.api_call_ledger run_key from the last 7 days "
            "matches a row in dagster.runs (#1649 H2, #1622)"
        ),
        violations="""
            select l.run_key, min(l.caller) as caller, count(*)::text as calls,
                   to_char(min(l.called_at) at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as first_called_at
            from staging.api_call_ledger l
            where l.called_at >= now() - interval '7 days'
              and l.run_key like 'dagster:%'
              and not exists (
                  select 1 from dagster.runs r
                  where r.run_id = substr(l.run_key, 9)
              )
            group by l.run_key
            order by count(*) desc, l.run_key
        """,
        population="""
            select count(distinct run_key)
            from staging.api_call_ledger
            where called_at >= now() - interval '7 days'
              and run_key like 'dagster:%'
        """,
    ),
    Invariant(
        id="oracle-magnitude-sanity",
        kind="critical",
        requires_table="mart.oracle_outcomes",
        claim=("no scheduled governed head carries an Oracle magnitude disagreement beyond 1.5x or below 0.67x"),
        violations=f"""
            {_SCHEDULED_HEADS_CTE}
            select heads.universe_id, o.run_id, o.subject_id, o.field,
                   round(o.ratio, 3)::text as ratio, o.served_value::text, o.oracle_value::text
            from heads
            join mart.oracle_outcomes o on o.run_id = heads.run_id
            where o.result = 'disagree'
              and (o.reason = 'sign_differs' or (o.ratio is not null and (o.ratio > 1.5 or o.ratio < 0.67)))
            order by 1, 2, 3, 4
        """,
        population=f"""
            {_SCHEDULED_HEADS_CTE}
            select count(*)
            from heads
            join mart.oracle_outcomes o on o.run_id = heads.run_id
            where o.result in ('agree', 'disagree')
        """,
    ),
    Invariant(
        id="question-coverage-zero-status-class-conflict",
        kind="critical",
        requires_table="mart.question_coverage_report",
        claim=(
            "the latest question coverage report for every scheduled governed head records zero status_class_conflict violations"
        ),
        violations=f"""
            {_SCHEDULED_HEADS_CTE},
            latest_reports as (
                select distinct on (heads.run_id) heads.universe_id, r.run_id, r.payload
                from heads
                join mart.question_coverage_report r on r.run_id = heads.run_id
                order by heads.run_id, r.created_at desc
            )
            select lr.universe_id, lr.run_id, q.key as question_id,
                   (q.value -> 'violations' ->> 'status_class_conflict') as conflicts
            from latest_reports lr
            cross join lateral jsonb_each(coalesce(lr.payload -> 'questions', '{{}}'::jsonb)) q
            where coalesce((q.value -> 'violations' ->> 'status_class_conflict')::int, 0) > 0
            order by 1, 2, 3
        """,
        population=f"""
            {_SCHEDULED_HEADS_CTE},
            latest_reports as (
                select distinct on (heads.run_id) heads.universe_id, r.run_id, r.payload
                from heads
                join mart.question_coverage_report r on r.run_id = heads.run_id
                order by heads.run_id, r.created_at desc
            )
            select count(*)
            from latest_reports lr
            cross join lateral jsonb_each(coalesce(lr.payload -> 'questions', '{{}}'::jsonb)) q
        """,
    ),
    Invariant(
        id="supply-chain-id-joinable",
        kind="critical",
        requires_table="mart.issuer_supply_chain_exposure",
        claim=(
            "every row in mart.issuer_supply_chain_exposure for a scheduled governed head joins to mart.capture_issuer_lineage by (run_id, issuer_id)"
        ),
        violations=f"""
            {_SCHEDULED_HEADS_CTE}
            select heads.universe_id, s.run_id, s.issuer_id
            from heads
            join mart.issuer_supply_chain_exposure s on s.run_id = heads.run_id
            where not exists (
                select 1 from mart.capture_issuer_lineage cil
                where cil.run_id = s.run_id and cil.issuer_id = s.issuer_id
            )
            order by 1, 2, 3
        """,
        population=f"""
            {_SCHEDULED_HEADS_CTE}
            select count(*)
            from heads
            join mart.issuer_supply_chain_exposure s on s.run_id = heads.run_id
        """,
    ),
)


def _rank_values(ranks: tuple[tuple[str, int], ...]) -> str:
    return ", ".join(f"('{family}', {rank})" for family, rank in ranks) or "(null::text, null::integer)"


def head_is_scheduled_sql(contract: EnvironmentContract) -> str:
    unscheduled = []
    for environment, prefixes in contract.unscheduled_id_prefixes().items():
        if not prefixes:
            continue
        names = ", ".join(f"'{name}'" for name in contract.environment_names(environment))
        likes = ", ".join(f"'{prefix}%'" for prefix in prefixes)
        unscheduled.append(
            f"(lower(trim(coalesce(h.environment, ''))) in ({names})"
            f" and coalesce(h.universe_id, '') like any (array[{likes}]))"
        )
    return f"not ({' or '.join(unscheduled)})" if unscheduled else "true"


def _render(invariant: Invariant, scheduled: str) -> Invariant:
    values = ", ".join(f"('{key}', '{issuer_class}')" for key, issuer_class in EXPECTED_INPUTS)
    ranks = _rank_values(MARKET_PRICE_PARSER_RANKS)

    def fill(sql: str) -> str:
        return (
            sql.replace("__EXPECTED_VALUES__", values)
            .replace("{PRIMARY_MARKET_PRICE_PARSER}", PRIMARY_MARKET_PRICE_PARSER)
            .replace("__MARKET_PRICE_PARSER_RANKS__", ranks)
            .replace("__HEAD_IS_SCHEDULED__", scheduled)
        )

    return Invariant(
        id=invariant.id,
        claim=invariant.claim,
        violations=fill(invariant.violations),
        population=fill(invariant.population),
        signals=None if invariant.signals is None else fill(invariant.signals),
        kind=invariant.kind,
        requires_table=invariant.requires_table,
    )


def render_invariants(contract: EnvironmentContract) -> tuple[Invariant, ...]:
    scheduled = head_is_scheduled_sql(contract)
    return tuple(_render(template, scheduled) for template in _TEMPLATES)


INVARIANTS: tuple[Invariant, ...] = render_invariants(load_environment_contract())


def _rows(connection: Any, sql: str, params: tuple[Any, ...] | None = None) -> list[tuple]:
    with connection.cursor() as cursor:
        if params is None:
            cursor.execute(sql)
        else:
            cursor.execute(sql, params)
        return cursor.fetchall()


def _default_connect(database_url: str) -> Any:
    return Postgres(
        url=database_url,
        connect_timeout=float(settings.database_connect_timeout_seconds),
    ).connect()


_INSERT_RESULT_SQL = """
    insert into ops.output_invariant_results (
        dagster_run_id, checked_at, invariant_id, kind, population, violation_count, deferred, sample_rows
    ) values (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
"""


def persist_results(
    connection: Any,
    results: Sequence[InvariantResult],
    *,
    dagster_run_id: str,
    checked_at: datetime,
) -> None:
    run_id = (dagster_run_id or "manual")[:64]
    with connection.cursor() as cursor:
        for result in results:
            cursor.execute(
                _INSERT_RESULT_SQL,
                (
                    run_id,
                    checked_at,
                    result.invariant_id,
                    result.kind,
                    result.population,
                    result.violation_count,
                    result.deferred,
                    json.dumps(list(result.sample_rows)),
                ),
            )


def check(
    database_url: str,
    *,
    require_coverage: bool = False,
    invariants: Sequence[Invariant] = INVARIANTS,
    connect: Callable[[str], Any] = _default_connect,
    persist: bool = False,
    dagster_run_id: str | None = None,
    checked_at: datetime | None = None,
    commit: bool = True,
) -> int:
    failures: list[str] = []
    results: list[InvariantResult] = []

    with connect(database_url) as connection:
        for invariant in invariants:
            missing_table = False
            if invariant.requires_table is not None:
                reg = _rows(connection, "select to_regclass(%s)", (invariant.requires_table,))
                missing_table = not reg or reg[0][0] is None
            if missing_table:
                population = 0
                violations = []
            else:
                population = int(_rows(connection, invariant.population)[0][0])
                violations = _rows(connection, invariant.violations)
            samples = tuple([str(field) for field in row] for row in violations[:5])
            if invariant.signals is not None and not missing_table:
                for row in _rows(connection, invariant.signals):
                    print(f"  SIGNAL   {invariant.id}: " + " ".join(str(field) for field in row))

            if invariant.kind == "fact":
                results.append(
                    InvariantResult(
                        invariant_id=invariant.id,
                        kind="fact",
                        population=population,
                        violation_count=len(violations),
                        sample_rows=samples,
                    )
                )
                if violations:
                    detail = "; ".join(" ".join(row) for row in samples)
                    print(
                        f"  FACT     {invariant.id}: {len(violations)} violation(s) — {invariant.claim}. Offending rows: {detail}"
                    )
                elif population == 0:
                    print(f"  FACT     {invariant.id}: examined 0 rows")
                else:
                    print(f"  ok       {invariant.id}: {population} row(s) examined")
                continue

            if violations:
                detail = "; ".join(" ".join(row) for row in samples)
                failures.append(
                    f"{invariant.id}: {len(violations)} violation(s) — {invariant.claim}. Offending rows: {detail}"
                )
            elif population == 0:
                print(f"  EMPTY    {invariant.id}: examined 0 rows, so it proved nothing")
                if require_coverage:
                    failures.append(f"{invariant.id}: examined 0 rows where real data was required")
            else:
                print(f"  ok       {invariant.id}: {population} row(s) examined")

            results.append(
                InvariantResult(
                    invariant_id=invariant.id,
                    kind="critical",
                    population=population,
                    violation_count=len(violations),
                    sample_rows=samples,
                )
            )

        if persist:
            persist_results(
                connection,
                results,
                dagster_run_id=dagster_run_id or "manual",
                checked_at=checked_at or datetime.now(UTC),
            )
            if commit and callable(getattr(connection, "commit", None)):
                connection.commit()

    for failure in failures:
        print(f"invariant failed: {failure}", file=sys.stderr)
    return 1 if failures else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--require-coverage", action="store_true")
    parser.add_argument("--persist", action="store_true")
    parser.add_argument("--dagster-run-id", default="manual")
    args = parser.parse_args(argv)
    return check(
        args.database_url,
        require_coverage=args.require_coverage,
        persist=args.persist,
        dagster_run_id=args.dagster_run_id,
    )


if __name__ == "__main__":
    raise SystemExit(main())
