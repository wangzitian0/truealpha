-- Add append-only immutability triggers on staging.sec_filing_covers and
-- ops.data_engine_boot_heartbeats (CF-8), and seed deepen_uncertain_cells_schedule
-- into mart.served_artifact for schedule registry parity (#1747).
-- Catalog-guarded and lock-safe on replay.

do $$
declare
    covers_rel oid := to_regclass('staging.sec_filing_covers');
    heartbeats_rel oid := to_regclass('ops.data_engine_boot_heartbeats');
begin
    if covers_rel is not null and not exists (
        select 1 from pg_trigger
        where tgrelid = covers_rel and not tgisinternal and tgname = 'trg_sec_filing_covers_append_only'
    ) then
        create trigger trg_sec_filing_covers_append_only
            before delete or update on staging.sec_filing_covers
            for each row execute function raw.reject_mutation();
    end if;

    if heartbeats_rel is not null and not exists (
        select 1 from pg_trigger
        where tgrelid = heartbeats_rel and not tgisinternal and tgname = 'trg_data_engine_boot_heartbeats_append_only'
    ) then
        create trigger trg_data_engine_boot_heartbeats_append_only
            before delete or update on ops.data_engine_boot_heartbeats
            for each row execute function raw.reject_mutation();
    end if;
end
$$;

with seed (artifact_key, lane, schedule_name, universe_like, family, served_to, wired) as (
    values
    ('deepen-uncertain-cells', 'deepening', 'deepen_uncertain_cells_schedule', null, 'daily', 'internal', false)
),
restored as (
    update mart.served_artifact as present
       set lane = seed.lane,
           schedule_name = seed.schedule_name,
           universe_like = seed.universe_like,
           family = seed.family,
           served_to = seed.served_to,
           wired = seed.wired
      from seed
     where present.artifact_key = seed.artifact_key
       and (present.lane, present.schedule_name, present.universe_like,
            present.family, present.served_to, present.wired)
           is distinct from
           (seed.lane, seed.schedule_name, seed.universe_like,
            seed.family, seed.served_to, seed.wired)
)
insert into mart.served_artifact (artifact_key, lane, schedule_name, universe_like, family, served_to, wired)
select seed.*
from seed
where not exists (select 1 from mart.served_artifact as present where present.artifact_key = seed.artifact_key)
on conflict (artifact_key) do nothing;
