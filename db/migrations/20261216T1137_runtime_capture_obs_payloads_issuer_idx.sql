-- Functional btree index on normalized_payload->>'issuer_id' for staging.capture_observation_payloads (#2128).
-- Eliminates full-table JSONB payload scans during issuer-scoped financial & segment queries.
-- Catalog-guarded via to_regclass() so boot replays acquire zero locks.

do $$
begin
    if to_regclass('staging.ix_capture_obs_payloads_issuer_id') is null then
        execute 'create index ix_capture_obs_payloads_issuer_id on staging.capture_observation_payloads using btree ((normalized_payload ->> ''issuer_id''))';
    end if;
end $$;
