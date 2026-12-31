-- #998: no SECURITY DEFINER routine outside the mart boundary may be callable by PUBLIC.
--
-- A definer routine executes with its owner's privileges. PostgreSQL grants EXECUTE on every
-- new routine to PUBLIC, so a definer helper in `staging` is, by default, a read path into
-- `staging.*` for any role holding USAGE on that schema -- which `db/roles.sql` gives to
-- `app_runtime` (the public web application's role, documented there as having no staging
-- access) and to `app_ops_reader`. #996 introduced exactly that shape while fixing a
-- different permission defect, and nothing failed.
--
-- The assertion is over the PROPERTY, not over the two routines #996 named: a definer helper
-- added later must be locked down by `db/roles.sql` or turn this red.
--
-- `proacl` is NULL until someone grants or revokes, and a NULL acl means the built-in default
-- -- which includes PUBLIC EXECUTE. Reading `proacl` alone would therefore find nothing on a
-- brand-new routine, reporting the most exposed case as clean. `acldefault('f', proowner)`
-- supplies what NULL stands for, so the check sees the privilege that is actually in force.
begin;

do $$
declare
    public_callable text;
begin
    select string_agg(routine, ', ' order by routine)
      into public_callable
    from (
        select p.oid::regprocedure::text as routine
        from pg_proc p
        join pg_namespace n on n.oid = p.pronamespace
        cross join lateral aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) entry
        where n.nspname = 'staging'
          and p.prosecdef
          and entry.grantee = 0                      -- 0 is PUBLIC
          and entry.privilege_type = 'EXECUTE'
    ) leaked;

    if public_callable is not null then
        raise exception
            'SECURITY DEFINER routine(s) in schema staging are callable by PUBLIC: %',
            public_callable;
    end if;
end;
$$;

-- #1344 made mart.entity_identity
-- set-based, so neither mart_readonly nor app_ops_reader may hold EXECUTE on the helpers,
-- while both roles still select from mart.entity_identity.
do $$
declare
    routine text;
begin
    foreach routine in array array[
        'staging.entity_survivor(uuid, timestamptz)',
        'staging.entity_alias_valid_to(bigint, timestamptz)'
    ] loop
        if to_regprocedure(routine) is null then
            raise exception 'mart.entity_identity helper % is missing from the chain', routine;
        end if;
    end loop;

    if has_function_privilege('mart_readonly', 'staging.entity_survivor(uuid, timestamptz)', 'EXECUTE') then
        raise exception 'mart_readonly must not execute staging.entity_survivor(uuid, timestamptz)';
    end if;
    if has_function_privilege('mart_readonly', 'staging.entity_alias_valid_to(bigint, timestamptz)', 'EXECUTE') then
        raise exception 'mart_readonly must not execute staging.entity_alias_valid_to(bigint, timestamptz)';
    end if;
    if has_function_privilege('app_ops_reader', 'staging.entity_survivor(uuid, timestamptz)', 'EXECUTE') then
        raise exception 'app_ops_reader must not execute staging.entity_survivor(uuid, timestamptz)';
    end if;
    if has_function_privilege('app_ops_reader', 'staging.entity_alias_valid_to(bigint, timestamptz)', 'EXECUTE') then
        raise exception 'app_ops_reader must not execute staging.entity_alias_valid_to(bigint, timestamptz)';
    end if;
end;
$$;

do $$
declare
    row_count bigint;
begin
    set local role mart_readonly;
    select count(*) into row_count from mart.entity_identity;
    reset role;

    set local role app_ops_reader;
    select count(*) into row_count from mart.entity_identity;
    reset role;
end;
$$;

do $$
declare
    login_inherits boolean;
    restricted_tbl text;
    row_count bigint;
begin
    select rolinherit into login_inherits
    from pg_roles
    where rolname = 'app_service_login';
    if login_inherits is distinct from false then
        raise exception 'app_service_login must be NOINHERIT (rolinherit=false), got %', login_inherits;
    end if;

    foreach restricted_tbl in array array[
        'raw.fetches',
        'staging.entities',
        'mart.current_pointer',
        'mart.current_pointer_head',
        'ops.nightly_verdicts',
        'ops.output_invariant_results',
        'ops.pipeline_trigger_requests',
        'ops.head_rollback_requests',
        'ops.data_engine_identity',
        'ops.data_engine_boot_heartbeats',
        'ops.capture_status',
        'ops.capture_meta_info'
    ] loop
        if has_table_privilege('mart_readonly', restricted_tbl, 'select') then
            raise exception 'mart_readonly must not select from %', restricted_tbl;
        end if;
    end loop;

    if has_schema_privilege('app_runtime', 'staging', 'USAGE') then
        raise exception 'app_runtime must not have USAGE on staging';
    end if;
    if not has_table_privilege('app_runtime', 'ops.pipeline_trigger_requests', 'INSERT') then
        raise exception 'app_runtime must have INSERT on ops.pipeline_trigger_requests';
    end if;
    if not has_table_privilege('app_runtime', 'ops.head_rollback_requests', 'INSERT') then
        raise exception 'app_runtime must have INSERT on ops.head_rollback_requests';
    end if;
    if has_table_privilege('app_runtime', 'ops.data_engine_boot_heartbeats', 'SELECT')
       or has_table_privilege('app_runtime', 'ops.data_engine_boot_heartbeats', 'INSERT') then
        raise exception 'app_runtime must not access ops.data_engine_boot_heartbeats';
    end if;
    if not has_table_privilege('data_engine_runtime', 'ops.data_engine_boot_heartbeats', 'INSERT') then
        raise exception 'data_engine_runtime must have INSERT on ops.data_engine_boot_heartbeats';
    end if;

    foreach restricted_tbl in array array[
        'staging.etf_constituent_facts',
        'staging.accepted_rulesets',
        'staging.accepted_ruleset_head',
        'staging.contract_objects',
        'staging.fund_holding_facts',
        'raw.capture_obligations',
        'raw.capture_obligation_results'
    ] loop
        if has_table_privilege('app_ops_reader', restricted_tbl, 'select') then
            raise exception 'app_ops_reader must not select pruned dead grant %', restricted_tbl;
        end if;
    end loop;

    set local role app_ops_reader;
    select count(*) into row_count from ops.nightly_verdicts;
    select count(*) into row_count from ops.output_invariant_results;
    select count(*) into row_count from ops.pipeline_trigger_requests;
    select count(*) into row_count from ops.head_rollback_requests;
    select count(*) into row_count from ops.data_engine_identity;
    select count(*) into row_count from ops.capture_status;
    select count(*) into row_count from ops.capture_meta_info;
    reset role;

    if not exists (
        select 1 from pg_roles
        where rolname = 'data_engine_runtime' and not rolsuper and not rolcanlogin
    ) then
        raise exception 'data_engine_runtime must exist as non-superuser nologin role';
    end if;
    if has_schema_privilege('data_engine_runtime', 'app', 'USAGE') then
        raise exception 'data_engine_runtime must not have USAGE on private schema app';
    end if;
    if has_table_privilege('data_engine_runtime', 'app.principal_credentials', 'SELECT') then
        raise exception 'data_engine_runtime must not select from app.principal_credentials';
    end if;

    if exists (
        select 1 from pg_attribute
        where attrelid = 'mart.universe_constituents'::regclass
          and attname = 'object_uri'
          and not attisdropped
    ) then
        raise exception 'mart.universe_constituents must not expose raw.fetches.object_uri';
    end if;

    set local role mart_readonly;
    select count(*) into row_count from mart.universe_constituents;
    reset role;

    if exists (
        select 1 from pg_attribute
        where attrelid = 'mart.issuer_observation_vintages'::regclass
          and attname = 'object_uri'
          and not attisdropped
    ) then
        raise exception 'mart.issuer_observation_vintages must not expose raw.fetches.object_uri';
    end if;

    set local role mart_readonly;
    select count(*) into row_count from mart.capture_snapshot_universe_members;
    select count(*) into row_count from mart.issuer_observation_vintages;
    reset role;
end;
$$;

rollback;
