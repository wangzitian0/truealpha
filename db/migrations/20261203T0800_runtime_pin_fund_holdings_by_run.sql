-- Pin fund holdings coverage and valuation views to capture run_id (#1743 RC4, CF-8).
-- Catalog-guarded so boot replays acquire zero ACCESS EXCLUSIVE locks.

do $$
begin
    if to_regclass('mart.fund_holdings_coverage_by_run') is null then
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
    end if;

    if to_regclass('mart.fund_holdings_valuation_by_run') is null then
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
    end if;
end $$;
