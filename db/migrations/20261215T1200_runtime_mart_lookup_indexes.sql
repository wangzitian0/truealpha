-- Runtime lookup indexes on mart.metric_node_values and mart.entity_identity,
-- plus mart.issuer_profiles view so mart_readonly callers of mart.issuer_basic_info
-- can scope entity_identity and profile lookups without full-mart scans (#2057, #2067).
-- Catalog-guarded via to_regclass() so boot replays acquire zero locks.

do $$
begin
    if to_regclass('mart.ix_metric_node_values_run_issuer_key_period') is null then
        execute 'create index ix_metric_node_values_run_issuer_key_period on mart.metric_node_values using btree (run_id, issuer_id, node_key, period desc, node_id)';
    end if;

    if to_regclass('mart.ix_mart_entity_identity_legacy_id') is null then
        execute 'create index ix_mart_entity_identity_legacy_id on mart.entity_identity using btree (legacy_id) where (legacy_id is not null)';
    end if;

    if to_regclass('mart.ix_mart_entity_identity_upper_legacy_id') is null then
        execute 'create index ix_mart_entity_identity_upper_legacy_id on mart.entity_identity using btree (upper(legacy_id)) where (legacy_id is not null)';
    end if;

    if to_regclass('mart.ix_mart_entity_identity_cik_padded') is null then
        execute 'create index ix_mart_entity_identity_cik_padded on mart.entity_identity using btree (lpad(btrim(cik), 10, ''0'')) where (cik is not null)';
    end if;

    if to_regclass('mart.ix_mart_entity_identity_upper_ticker') is null then
        execute 'create index ix_mart_entity_identity_upper_ticker on mart.entity_identity using btree (upper(current_ticker)) where (current_ticker is not null)';
    end if;

    if to_regclass('mart.ix_mart_entity_identity_upper_lei') is null then
        execute 'create index ix_mart_entity_identity_upper_lei on mart.entity_identity using btree (upper(lei)) where (lei is not null)';
    end if;

    if to_regclass('mart.issuer_profiles') is null then
        execute $vc$
            create or replace view mart.issuer_profiles as
            select issuer_id,
                   cik,
                   sic,
                   sic_description,
                   category,
                   state_of_incorporation,
                   fiscal_year_end,
                   primary_exchange,
                   entity_type,
                   knowable_at,
                   recorded_at
            from staging.issuer_profiles
        $vc$;
    end if;

    if exists (select 1 from pg_roles where rolname = 'mart_readonly') then
        execute 'grant select on mart.issuer_profiles to mart_readonly';
    end if;

    if exists (select 1 from pg_roles where rolname = 'app_ops_reader') then
        execute 'grant select on mart.issuer_profiles to app_ops_reader';
    end if;
end $$;
