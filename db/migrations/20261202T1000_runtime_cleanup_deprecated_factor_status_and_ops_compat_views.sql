-- Drop deprecated factor_validation_status columns and retired staging/mart ops compatibility views (#1747).
-- Catalog-guarded so boot replays under lock_timeout take zero locks.

do $$
begin
    if to_regclass('ops.capture_status') is not null
       and to_regprocedure('staging.validate_core_snapshot()') is not null
       and position('mart.capture_status' in lower(pg_get_functiondef('staging.validate_core_snapshot()'::regprocedure))) > 0 then
        execute $fn$
        create or replace function staging.validate_core_snapshot()
         returns trigger
         language plpgsql
        as $function$
        declare
            capture_status ops.capture_status%rowtype;
            release_exists boolean;
            release_matches_plan boolean;
        begin
            select * into capture_status from ops.capture_status where run_id = new.run_id;
            if capture_status.run_id is null
               or capture_status.environment <> (select environment from mart.environment_identity)
               or capture_status.obligation_count <> new.observation_count
               or capture_status.terminal_count <> capture_status.obligation_count
               or capture_status.success_count + capture_status.unchanged_count <> capture_status.obligation_count
               or capture_status.unavailable_count <> 0
               or capture_status.skipped_count <> 0
               or capture_status.failed_count <> 0
               or not capture_status.complete
               or capture_status.universe_id <> new.universe_id
               or capture_status.universe_version <> new.universe_version
               or capture_status.universe_sha256 <> new.universe_sha256
               or capture_status.cutoff <> new.cutoff then
                raise check_violation using message = 'core snapshot requires one complete exact capture run matching its own obligation count';
            end if;
            select exists (
                select 1 from staging.contract_objects
                 where contract_id = new.release_manifest_id and contract_kind = 'release_manifest'
            ) into release_exists;
            select exists (
                select 1 from raw.capture_run_plans
                 where run_id = new.run_id and release_manifest_id = new.release_manifest_id
            ) into release_matches_plan;
            if not release_exists or not release_matches_plan then
                raise check_violation using message = 'core snapshot release is not durable or does not match its run plan';
            end if;
            if raw.canonical_sha256(new.payload) <> new.content_sha256 then
                raise check_violation using message = 'core snapshot payload hash does not match';
            end if;
            return new;
        end;
        $function$;
        $fn$;
    end if;
end $$;

do $$
declare
    tbl text;
    rel regclass;
begin
    foreach tbl in array array[
        'mart.fund_virtual_company',
        'mart.issuer_analyst_ratings',
        'mart.issuer_supply_chain_exposure',
        'mart.issuer_theme_purity',
        'mart.metric_node_values',
        'mart.strategy_decisions'
    ] loop
        rel := to_regclass(tbl);
        if rel is not null and exists (
            select 1
            from pg_attribute a
            where a.attrelid = rel
              and a.attname = 'factor_validation_status'
              and not a.attisdropped
        ) then
            execute format('alter table %s drop column if exists factor_validation_status', tbl);
        end if;
    end loop;
end $$;

do $$
declare
    rec record;
    compat_oid regclass;
begin
    for rec in
        select *
        from (
            values
                ('staging.pipeline_trigger_requests', 'ops.pipeline_trigger_requests'),
                ('staging.head_rollback_requests', 'ops.head_rollback_requests'),
                ('mart.nightly_verdicts', 'ops.nightly_verdicts'),
                ('mart.output_invariant_results', 'ops.output_invariant_results'),
                ('mart.data_engine_identity', 'ops.data_engine_identity'),
                ('mart.capture_meta_info', 'ops.capture_meta_info'),
                ('mart.capture_status', 'ops.capture_status')
        ) as t(compat_view, ops_rel)
    loop
        compat_oid := to_regclass(rec.compat_view);
        if compat_oid is not null
           and to_regclass(rec.ops_rel) is not null
           and exists (select 1 from pg_class where oid = compat_oid and relkind = 'v') then
            execute format('drop view if exists %s', rec.compat_view);
        end if;
    end loop;
end $$;
