-- Persist data-engine container boot identity in ops.data_engine_boot_heartbeats (#1982).
-- Guarded by catalog checks so boot replays under lock_timeout take zero locks.

create schema if not exists ops;

do $$
begin
    if to_regclass('ops.data_engine_boot_heartbeats') is null then
        create table ops.data_engine_boot_heartbeats (
            id bigserial primary key,
            git_sha text not null,
            image_digest text not null default '',
            booted_at timestamptz not null default clock_timestamp()
        );
    end if;

    if to_regclass('ops.ix_data_engine_boot_heartbeats_booted_at') is null then
        create index ix_data_engine_boot_heartbeats_booted_at
            on ops.data_engine_boot_heartbeats (booted_at desc);
    end if;
end $$;

do $$
declare
    rel regclass := to_regclass('ops.data_engine_identity');
begin
    if rel is null or position('data_engine_boot_heartbeats' in lower(pg_get_viewdef(rel, true))) = 0 then
        execute $vc$
            create or replace view ops.data_engine_identity as
            select
                capture_run_plans.run_id,
                capture_run_plans.release_manifest_id,
                coalesce(capture_run_plans.payload ->> 'data_engine_git_sha'::text, 'unknown'::text) as git_sha,
                coalesce(capture_run_plans.payload ->> 'data_engine_image_digest'::text, 'unknown'::text) as image_digest,
                capture_run_plans.created_at
            from raw.capture_run_plans
            union all
            select
                'boot:'::text || data_engine_boot_heartbeats.id::text as run_id,
                ''::text as release_manifest_id,
                data_engine_boot_heartbeats.git_sha,
                coalesce(nullif(data_engine_boot_heartbeats.image_digest, ''::text), 'unknown'::text) as image_digest,
                data_engine_boot_heartbeats.booted_at as created_at
            from ops.data_engine_boot_heartbeats
        $vc$;
    end if;
end $$;
