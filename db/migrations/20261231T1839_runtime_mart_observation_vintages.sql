-- Add catalog-guarded mart.capture_snapshot_universe_members and mart.issuer_observation_vintages views
-- plus B-tree listing lookup indexes on mart.entity_identity (refs #2191).
-- Zero locks acquired on boot replay when objects already exist.
-- NEVER expose raw.fetches.object_uri in any mart view.

do $$
begin
    if to_regclass('mart.ix_mart_entity_identity_lower_listing_id') is null then
        execute 'create index ix_mart_entity_identity_lower_listing_id on mart.entity_identity using btree (lower(listing_id)) where (listing_id is not null)';
    end if;

    if to_regclass('mart.ix_mart_entity_identity_listing_ticker') is null then
        execute 'create index ix_mart_entity_identity_listing_ticker on mart.entity_identity using btree (upper(split_part(listing_id, '':'', 3))) where (listing_id is not null)';
    end if;

    if to_regclass('mart.capture_snapshot_universe_members') is null then
        execute $vc$
create view mart.capture_snapshot_universe_members as
select s.run_id,
       s.cutoff,
       s.universe_id,
       s.universe_version,
       s.universe_sha256,
       m.issuer_id
from staging.core_snapshots s
join staging.core_snapshot_members m using (snapshot_id)
$vc$;
    end if;

    if to_regclass('mart.issuer_observation_vintages') is null then
        execute $vc$
create view mart.issuer_observation_vintages as
select o.observation_id,
       o.subject_kind,
       o.subject_id,
       (p.normalized_payload ->> 'issuer_id'::text) as payload_issuer_id,
       (p.normalized_payload ->> 'listing_id'::text) as payload_listing_id,
       o.semantic_type,
       o.semantic_version,
       o.valid_from,
       o.valid_to,
       o.knowable_at,
       o.recorded_at,
       o.parser_version,
       o.mapping_version,
       o.is_restatement,
       o.supersedes_observation_id,
       o.confidence,
       o.freshness_state,
       o.normalized_payload_sha256,
       o.source_vintage_id,
       v.source_request_id,
       v.source_record_id as vintage_record_id,
       v.source_published_at,
       v.raw_object_id,
       v.raw_fetch_id,
       f.source as raw_source,
       f.source_record_id as raw_source_record_id,
       f.payload_sha256 as raw_payload_sha256,
       f.content_type as raw_content_type,
       f.byte_length as raw_byte_length,
       f.fetched_at as raw_fetched_at,
       (p.normalized_payload -> 'vintage'::text) as vintage_json,
       (select coalesce(jsonb_object_agg(kv.key, kv.value), '{}'::jsonb)
          from jsonb_each(p.normalized_payload) kv(key, value)
         where kv.key <> 'vintage'::text
           and jsonb_typeof(kv.value) = any (array['string'::text, 'number'::text, 'boolean'::text])) as scalar_fields
from staging.capture_normalized_observations o
join staging.capture_observation_payloads p using (observation_id)
left join raw.capture_source_vintages v using (source_vintage_id)
left join raw.fetches f on f.id = v.raw_fetch_id
$vc$;
    end if;

    if exists (select 1 from pg_roles where rolname = 'mart_readonly') then
        if not has_table_privilege('mart_readonly', 'mart.capture_snapshot_universe_members', 'select') then
            execute 'grant select on mart.capture_snapshot_universe_members to mart_readonly';
        end if;
        if not has_table_privilege('mart_readonly', 'mart.issuer_observation_vintages', 'select') then
            execute 'grant select on mart.issuer_observation_vintages to mart_readonly';
        end if;
    end if;

    if exists (select 1 from pg_roles where rolname = 'app_ops_reader') then
        if not has_table_privilege('app_ops_reader', 'mart.capture_snapshot_universe_members', 'select') then
            execute 'grant select on mart.capture_snapshot_universe_members to app_ops_reader';
        end if;
        if not has_table_privilege('app_ops_reader', 'mart.issuer_observation_vintages', 'select') then
            execute 'grant select on mart.issuer_observation_vintages to app_ops_reader';
        end if;
    end if;
end $$;
