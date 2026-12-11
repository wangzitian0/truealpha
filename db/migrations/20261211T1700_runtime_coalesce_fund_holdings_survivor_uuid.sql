-- Coalesce fund_id via canonical survivor UUID across mart.fund_holdings* views (#2067).
-- Catalog-guarded so boot replays acquire zero ACCESS EXCLUSIVE locks.

do $mig$
declare
    fh_reg regclass := to_regclass('mart.fund_holdings');
    fhr_reg regclass := to_regclass('mart.fund_holdings_resolved');
    fh_def text := case when fh_reg is not null then pg_get_viewdef(fh_reg, true) else '' end;
    fhr_def text := case when fhr_reg is not null then pg_get_viewdef(fhr_reg, true) else '' end;
begin
    if fh_reg is not null
       and fhr_reg is not null
       and position('superseded_by' in fh_def) > 0
       and position('fund_sup' in fhr_def) > 0 then
        return;
    end if;

    execute 'drop view if exists mart.fund_holdings_valuation_by_run';
    execute 'drop view if exists mart.fund_holdings_coverage_by_run';
    execute 'drop materialized view if exists mart.fund_holdings_valuation';
    execute 'drop materialized view if exists mart.fund_holdings_coverage';
    execute 'drop materialized view if exists mart.fund_holdings_resolved';
    execute 'drop materialized view if exists mart.fund_holdings';

    execute $vc$
        create materialized view mart.fund_holdings as
        with recursive merge_edges as (
            select distinct on (relation.from_entity_id)
                   relation.from_entity_id,
                   relation.to_entity_id
            from staging.entity_relations relation
            where relation.relation_type = 'superseded_by'::text
              and not exists (
                  select 1
                  from staging.entity_retractions retraction
                  where retraction.relation_id = relation.relation_id
              )
            order by relation.from_entity_id, relation.transaction_time desc, relation.relation_id desc
        ), survivor_walk(entity_id, current_id, depth) as (
            select entity.entity_id,
                   entity.entity_id,
                   0 as depth
            from staging.entities entity
            union all
            select walk.entity_id,
                   edge.to_entity_id,
                   walk.depth + 1
            from survivor_walk walk
            join merge_edges edge on edge.from_entity_id = walk.current_id
            where walk.depth < 32
        ), survivors as (
            select distinct on (walk.entity_id)
                   walk.entity_id,
                   walk.current_id as survivor_id
            from survivor_walk walk
            order by walk.entity_id, walk.depth desc
        )
        select distinct on (
                   coalesce(fund_sup.survivor_id, facts.fund_id),
                   facts.report_period,
                   facts.transaction_time,
                   facts.isin,
                   facts.cusip,
                   facts.holding_name
               )
               coalesce(fund_sup.survivor_id, facts.fund_id)::text as fund_id,
               fund_name.value as fund_name,
               facts.holding_id::text as holding_id,
               facts.holding_name,
               facts.isin,
               facts.cusip,
               facts.report_period,
               facts.transaction_time,
               facts.percent_of_net_assets,
               facts.value_usd,
               facts.balance,
               facts.confidence,
               facts.raw_ref
        from staging.fund_holding_facts facts
        left join survivors fund_sup on fund_sup.entity_id = facts.fund_id
        left join lateral (
            select alias.value
            from staging.entity_aliases alias
            where (alias.entity_id = coalesce(fund_sup.survivor_id, facts.fund_id) or alias.entity_id = facts.fund_id)
              and alias.scheme = 'name'::text
            order by (alias.entity_id = coalesce(fund_sup.survivor_id, facts.fund_id)) desc,
                     alias.confidence desc,
                     alias.transaction_time desc,
                     alias.alias_id desc
            limit 1
        ) fund_name on true
        order by coalesce(fund_sup.survivor_id, facts.fund_id),
                 facts.report_period,
                 facts.transaction_time,
                 facts.isin,
                 facts.cusip,
                 facts.holding_name,
                 (facts.fund_id = coalesce(fund_sup.survivor_id, facts.fund_id)) desc,
                 facts.recorded_at desc,
                 facts.id desc
        with data
    $vc$;

    execute $vc$
        create materialized view mart.fund_holdings_resolved as
        with recursive merge_edges as (
            select distinct on (relation.from_entity_id)
                   relation.from_entity_id,
                   relation.to_entity_id
            from staging.entity_relations relation
            where relation.relation_type = 'superseded_by'::text
              and not exists (
                  select 1
                  from staging.entity_retractions retraction
                  where retraction.relation_id = relation.relation_id
              )
            order by relation.from_entity_id, relation.transaction_time desc, relation.relation_id desc
        ), survivor_walk(entity_id, current_id, depth) as (
            select entity.entity_id,
                   entity.entity_id,
                   0 as depth
            from staging.entities entity
            union all
            select walk.entity_id,
                   edge.to_entity_id,
                   walk.depth + 1
            from survivor_walk walk
            join merge_edges edge on edge.from_entity_id = walk.current_id
            where walk.depth < 32
        ), survivors as (
            select distinct on (walk.entity_id)
                   walk.entity_id,
                   walk.current_id as survivor_id
            from survivor_walk walk
            order by walk.entity_id, walk.depth desc
        ), resolved as (
            select coalesce(fund_sup.survivor_id::text, holdings.fund_id) as fund_id,
                   holdings.fund_name,
                   holdings.holding_id,
                   holdings.holding_name,
                   holdings.isin,
                   holdings.cusip,
                   holdings.report_period,
                   holdings.transaction_time,
                   holdings.percent_of_net_assets,
                   holdings.value_usd,
                   holdings.balance,
                   holdings.confidence,
                   holdings.raw_ref,
                   coalesce(
                       nullif(holdings.holding_id, ''::text)::uuid,
                       (
                           select alias.entity_id
                           from staging.entity_aliases alias
                           where alias.scheme = 'isin'::text
                             and alias.value = upper(holdings.isin)
                           order by alias.transaction_time desc, alias.confidence desc, alias.alias_id desc
                           limit 1
                       )
                   ) as holding_uuid
            from mart.fund_holdings holdings
            left join survivors fund_sup
              on fund_sup.entity_id = case
                  when holdings.fund_id ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
                  then holdings.fund_id::uuid
                  else null::uuid
              end
        ), linked as (
            select resolved.*,
                   coalesce(
                       (
                           select coalesce(sup.survivor_id, rel.from_entity_id)
                           from staging.entity_relations rel
                           left join survivors sup on sup.entity_id = rel.from_entity_id
                           where rel.to_entity_id = resolved.holding_uuid
                             and rel.relation_type = 'issues'::text
                           order by rel.transaction_time desc, rel.relation_id desc
                           limit 1
                       ),
                       coalesce(self_sup.survivor_id, resolved.holding_uuid)
                   ) as issuer_uuid
            from resolved
            left join survivors self_sup on self_sup.entity_id = resolved.holding_uuid
        ), resolved_rows as (
            select linked.fund_id,
                   linked.fund_name,
                   linked.report_period,
                   linked.transaction_time,
                   linked.holding_name,
                   linked.isin,
                   linked.cusip,
                   linked.percent_of_net_assets,
                   linked.value_usd,
                   linked.issuer_uuid::text as issuer_entity,
                   coalesce(listing_alias.ticker, holding_ticker.value, issuer_ticker.value) as ticker,
                   coalesce(
                       listing_alias.listing_id,
                       case
                           when coalesce(listing_alias.ticker, holding_ticker.value, issuer_ticker.value) is not null
                           then 'listing:xnas:'::text || lower(coalesce(listing_alias.ticker, holding_ticker.value, issuer_ticker.value))
                           else null::text
                       end
                   ) as listing_id
            from linked
            left join lateral (
                select
                    case
                        when alias.scheme = 'mic-ticker'::text then upper(split_part(alias.value, ':'::text, 2))
                        when alias.scheme = 'legacy-id'::text and alias.value ~ '^listing:[0-9a-z]{4}:[0-9a-z][0-9a-z.\-]*$'::text
                        then upper(split_part(alias.value, ':'::text, 3))
                        when alias.scheme = 'ticker'::text then upper(alias.value)
                        else null::text
                    end as ticker,
                    case
                        when alias.scheme = 'legacy-id'::text and alias.value ~ '^listing:[0-9a-z]{4}:[0-9a-z][0-9a-z.\-]*$'::text
                        then alias.value
                        when alias.scheme = 'mic-ticker'::text
                        then ('listing:'::text || lower(split_part(alias.value, ':'::text, 1))) || ':'::text || lower(split_part(alias.value, ':'::text, 2))
                        else null::text
                    end as listing_id
                from staging.entity_relations rel
                join staging.entity_aliases alias on alias.entity_id = rel.to_entity_id
                where rel.from_entity_id = linked.holding_uuid
                  and rel.relation_type = 'listed_as'::text
                  and (
                      alias.scheme = 'mic-ticker'::text
                      or alias.scheme = 'ticker'::text
                      or (alias.scheme = 'legacy-id'::text and alias.value ~ '^listing:[0-9a-z]{4}:[0-9a-z][0-9a-z.\-]*$'::text)
                  )
                order by (alias.scheme = 'mic-ticker'::text) desc,
                         (alias.scheme = 'legacy-id'::text) desc,
                         alias.confidence desc,
                         alias.transaction_time desc,
                         alias.alias_id desc
                limit 1
            ) listing_alias on true
            left join lateral (
                select upper(alias.value) as value
                from staging.entity_aliases alias
                where alias.entity_id = linked.holding_uuid and alias.scheme = 'ticker'::text
                order by alias.transaction_time desc, alias.confidence desc, alias.alias_id desc
                limit 1
            ) holding_ticker on true
            left join lateral (
                select upper(alias.value) as value
                from staging.entity_aliases alias
                where alias.entity_id = linked.issuer_uuid and alias.scheme = 'ticker'::text
                order by alias.transaction_time desc, alias.confidence desc, alias.alias_id desc
                limit 1
            ) issuer_ticker on true
        )
        select distinct on (
                   resolved_rows.fund_id,
                   resolved_rows.report_period,
                   resolved_rows.transaction_time,
                   resolved_rows.isin,
                   resolved_rows.cusip,
                   resolved_rows.holding_name
               )
               resolved_rows.fund_id,
               resolved_rows.fund_name,
               resolved_rows.report_period,
               resolved_rows.transaction_time,
               resolved_rows.holding_name,
               resolved_rows.isin,
               resolved_rows.cusip,
               resolved_rows.percent_of_net_assets,
               resolved_rows.value_usd,
               resolved_rows.issuer_entity,
               resolved_rows.ticker,
               resolved_rows.listing_id
        from resolved_rows
        order by resolved_rows.fund_id,
                 resolved_rows.report_period,
                 resolved_rows.transaction_time,
                 resolved_rows.isin,
                 resolved_rows.cusip,
                 resolved_rows.holding_name,
                 (resolved_rows.listing_id is not null) desc,
                 (resolved_rows.ticker is not null) desc
        with data
    $vc$;

    execute $vc$
        create materialized view mart.fund_holdings_coverage as
        select fund_holdings_resolved.fund_id,
               fund_holdings_resolved.report_period,
               fund_holdings_resolved.transaction_time,
               count(*) as lines,
               count(*) filter (where fund_holdings_resolved.listing_id is not null) as resolved_lines,
               coalesce(sum(fund_holdings_resolved.percent_of_net_assets), 0::numeric) as total_weight_pct,
               coalesce(sum(fund_holdings_resolved.percent_of_net_assets) filter (where fund_holdings_resolved.listing_id is not null), 0::numeric) as resolved_weight_pct
        from mart.fund_holdings_resolved
        group by fund_holdings_resolved.fund_id, fund_holdings_resolved.report_period, fund_holdings_resolved.transaction_time
        with data
    $vc$;

    execute $vc$
        create materialized view mart.fund_holdings_valuation as
        with newest as (
            select distinct on (fund_holdings.fund_id)
                   fund_holdings.fund_id,
                   fund_holdings.report_period,
                   fund_holdings.transaction_time
            from mart.fund_holdings
            order by fund_holdings.fund_id, fund_holdings.report_period desc, fund_holdings.transaction_time desc
        )
        select resolved.fund_id,
               resolved.fund_name,
               resolved.report_period,
               resolved.transaction_time,
               resolved.holding_name,
               resolved.isin,
               resolved.cusip,
               resolved.percent_of_net_assets,
               resolved.value_usd,
               resolved.issuer_entity,
               resolved.ticker,
               resolved.listing_id
        from mart.fund_holdings_resolved resolved
        join newest using (fund_id, report_period, transaction_time)
        with data
    $vc$;

    execute 'create unique index uq_mart_fund_holdings on mart.fund_holdings using btree (fund_id, report_period, transaction_time, isin, cusip, holding_name) nulls not distinct';
    execute 'create unique index uq_mart_fund_holdings_resolved on mart.fund_holdings_resolved using btree (fund_id, report_period, transaction_time, isin, cusip, holding_name) nulls not distinct';
    execute 'create unique index uq_mart_fund_holdings_coverage on mart.fund_holdings_coverage using btree (fund_id, report_period, transaction_time) nulls not distinct';
    execute 'create unique index uq_mart_fund_holdings_valuation on mart.fund_holdings_valuation using btree (fund_id, report_period, transaction_time, isin, cusip, holding_name) nulls not distinct';

    execute $vc$
        create view mart.fund_holdings_coverage_by_run as
        select cr.run_id,
               cov.fund_id,
               cov.report_period,
               cov.transaction_time,
               cov.lines,
               cov.resolved_lines,
               cov.total_weight_pct,
               cov.resolved_weight_pct
        from raw.capture_runs cr
        join raw.capture_campaigns cc on cc.campaign_id = cr.campaign_id
        cross join lateral (
            select distinct on (c.fund_id)
                   c.fund_id,
                   c.report_period,
                   c.transaction_time,
                   c.lines,
                   c.resolved_lines,
                   c.total_weight_pct,
                   c.resolved_weight_pct
            from mart.fund_holdings_coverage c
            left join mart.fund_virtual_company f
              on f.run_id = cr.run_id and f.fund_id = c.fund_id
            where c.transaction_time <= coalesce(f.cutoff, cc.cutoff)
            order by c.fund_id,
                     (f.report_period is not null and c.report_period = f.report_period) desc,
                     c.report_period desc,
                     c.transaction_time desc
        ) cov
    $vc$;

    execute $vc$
        create view mart.fund_holdings_valuation_by_run as
        select cov.run_id,
               resolved.fund_id,
               resolved.fund_name,
               resolved.report_period,
               resolved.transaction_time,
               resolved.holding_name,
               resolved.isin,
               resolved.cusip,
               resolved.percent_of_net_assets,
               resolved.value_usd,
               resolved.issuer_entity,
               resolved.ticker,
               resolved.listing_id
        from mart.fund_holdings_coverage_by_run cov
        join mart.fund_holdings_resolved resolved
          on resolved.fund_id = cov.fund_id
         and resolved.report_period = cov.report_period
         and resolved.transaction_time = cov.transaction_time
    $vc$;

    if exists (select 1 from pg_roles where rolname = 'mart_readonly') then
        execute 'grant select on mart.fund_holdings, mart.fund_holdings_resolved, mart.fund_holdings_coverage, mart.fund_holdings_valuation, mart.fund_holdings_coverage_by_run, mart.fund_holdings_valuation_by_run to mart_readonly';
    end if;
    if exists (select 1 from pg_roles where rolname = 'app_ops_reader') then
        execute 'grant select on mart.fund_holdings, mart.fund_holdings_resolved, mart.fund_holdings_coverage, mart.fund_holdings_valuation, mart.fund_holdings_coverage_by_run, mart.fund_holdings_valuation_by_run to app_ops_reader';
    end if;
end
$mig$;
