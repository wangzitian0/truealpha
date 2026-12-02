-- Append-only company guidance facts + allow deepen_uncertain_cells_pipeline trigger (#1994).
-- Catalog-guarded so boot replays under lock_timeout take zero locks.

do $$
declare
    guidance_rel oid := to_regclass('staging.company_guidance_facts');
    guidance_idx oid := to_regclass('staging.idx_company_guidance_facts_cik_knowable');
    trigger_rel oid := to_regclass('ops.pipeline_trigger_requests');
    cdef text;
begin
    if guidance_rel is null then
        create table staging.company_guidance_facts (
            id bigserial primary key,
            cik integer not null,
            metric_basis text not null,
            growth_pct numeric not null,
            fiscal_period text,
            knowable_at timestamptz not null,
            evidence_ref text not null,
            evidence_quote text not null,
            extractor text not null,
            confidence numeric(7,6) not null,
            recorded_at timestamptz not null default clock_timestamp()
        );
        guidance_rel := to_regclass('staging.company_guidance_facts');
    end if;

    if guidance_idx is null then
        create index idx_company_guidance_facts_cik_knowable
            on staging.company_guidance_facts (cik, knowable_at desc, id desc);
    end if;

    if guidance_rel is not null and not exists (
        select 1 from pg_trigger
        where tgrelid = guidance_rel and not tgisinternal and tgname = 'trg_company_guidance_facts_append_only'
    ) then
        create trigger trg_company_guidance_facts_append_only
            before delete or update on staging.company_guidance_facts
            for each row execute function raw.reject_mutation();
    end if;

    if trigger_rel is not null and exists (select 1 from pg_class where oid = trigger_rel and relkind = 'r') then
        select pg_get_constraintdef(c.oid) into cdef
        from pg_constraint c
        where c.conrelid = trigger_rel and c.conname = 'pipeline_trigger_requests_job_name_check';
        if cdef is null or position('deepen_uncertain_cells_pipeline' in cdef) = 0 then
            alter table ops.pipeline_trigger_requests drop constraint if exists pipeline_trigger_requests_job_name_check;
            alter table ops.pipeline_trigger_requests
                add constraint pipeline_trigger_requests_job_name_check
                check (job_name = any (array[
                    'topt_live_pipeline'::text,
                    'qqq_live_pipeline'::text,
                    'sp500_live_pipeline'::text,
                    'canary_live_pipeline'::text,
                    'nightly_backtest_pipeline'::text,
                    'research_card_materialization_pipeline'::text,
                    'deepen_uncertain_cells_pipeline'::text
                ]));
        end if;
    end if;
end $$;
