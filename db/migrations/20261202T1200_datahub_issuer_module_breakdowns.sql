-- Add partner, shock-scenario, and per-analyst breakdown columns to mart issuer modules (#1743).
-- Catalog-guarded so boot replays under lock_timeout take zero locks.

do $$
declare
    sc_rel regclass := to_regclass('mart.issuer_supply_chain_exposure');
    ar_rel regclass := to_regclass('mart.issuer_analyst_ratings');
begin
    if sc_rel is not null and not exists (
        select 1
        from pg_attribute a
        where a.attrelid = sc_rel
          and a.attname = 'partners_json'
          and not a.attisdropped
    ) then
        alter table mart.issuer_supply_chain_exposure
            add column partners_json jsonb not null default '[]'::jsonb;
    end if;

    if sc_rel is not null and not exists (
        select 1
        from pg_attribute a
        where a.attrelid = sc_rel
          and a.attname = 'scenario_exposures_json'
          and not a.attisdropped
    ) then
        alter table mart.issuer_supply_chain_exposure
            add column scenario_exposures_json jsonb not null default '[]'::jsonb;
    end if;

    if ar_rel is not null and not exists (
        select 1
        from pg_attribute a
        where a.attrelid = ar_rel
          and a.attname = 'analysts_json'
          and not a.attisdropped
    ) then
        alter table mart.issuer_analyst_ratings
            add column analysts_json jsonb not null default '[]'::jsonb;
    end if;
end $$;
