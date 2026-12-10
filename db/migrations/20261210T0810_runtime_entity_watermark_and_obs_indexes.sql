-- Indexes eliminating sequential scans on entity_evidence_watermark() and observation lookups (refs #2054).
-- Catalog-guarded via to_regclass() so replaying migrations acquires zero table locks.

do $$
begin
    if to_regclass('staging.ix_capture_obs_recorded_at') is null then
        execute 'create index ix_capture_obs_recorded_at on staging.capture_normalized_observations using btree (recorded_at desc)';
    end if;

    if to_regclass('staging.ix_fund_holding_facts_recorded_at') is null then
        execute 'create index ix_fund_holding_facts_recorded_at on staging.fund_holding_facts using btree (recorded_at desc)';
    end if;

    if to_regclass('staging.ix_entity_aliases_recorded_at') is null then
        execute 'create index ix_entity_aliases_recorded_at on staging.entity_aliases using btree (recorded_at desc)';
    end if;

    if to_regclass('staging.ix_entity_relations_recorded_at') is null then
        execute 'create index ix_entity_relations_recorded_at on staging.entity_relations using btree (recorded_at desc)';
    end if;

    if to_regclass('staging.ix_capture_obs_subject_semantic_knowable') is null then
        execute 'create index ix_capture_obs_subject_semantic_knowable on staging.capture_normalized_observations using btree (subject_id, semantic_type, knowable_at desc)';
    end if;
end $$;
