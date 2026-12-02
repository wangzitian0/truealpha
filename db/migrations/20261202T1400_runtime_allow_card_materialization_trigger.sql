-- Allow research_card_materialization_pipeline in ops.pipeline_trigger_requests (#44).
-- Catalog-guarded so boot replays under lock_timeout take zero locks.

do $$
declare
    rel oid := to_regclass('ops.pipeline_trigger_requests');
    cdef text;
begin
    if rel is not null and exists (select 1 from pg_class where oid = rel and relkind = 'r') then
        select pg_get_constraintdef(c.oid) into cdef
        from pg_constraint c
        where c.conrelid = rel and c.conname = 'pipeline_trigger_requests_job_name_check';
        if cdef is null or position('research_card_materialization_pipeline' in cdef) = 0 then
            alter table ops.pipeline_trigger_requests drop constraint if exists pipeline_trigger_requests_job_name_check;
            alter table ops.pipeline_trigger_requests
                add constraint pipeline_trigger_requests_job_name_check
                check (job_name = any (array[
                    'topt_live_pipeline'::text,
                    'qqq_live_pipeline'::text,
                    'sp500_live_pipeline'::text,
                    'canary_live_pipeline'::text,
                    'nightly_backtest_pipeline'::text,
                    'research_card_materialization_pipeline'::text
                ]));
        end if;
    end if;
end $$;
