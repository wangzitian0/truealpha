-- Materialize scalar columns on staging.model_invocations and partial error/429 ledger index
-- so Admin DataHub queries avoid TOAST JSONB decompression and 14d text ILIKE scans (refs #2057).
-- Metadata-only guarded DDL; zero table rewrites or backfill updates during boot migrations.

do $$
begin
    if exists (
        select 1
        from pg_class c
        join pg_namespace n on n.oid = c.relnamespace
        where n.nspname = 'staging' and c.relname = 'model_invocations' and c.relkind = 'r'
    ) then
        if not exists (
            select 1
            from information_schema.columns
            where table_schema = 'staging'
              and table_name = 'model_invocations'
              and column_name = 'decision_outcome'
        ) then
            alter table staging.model_invocations add column decision_outcome text;
        end if;

        if not exists (
            select 1
            from information_schema.columns
            where table_schema = 'staging'
              and table_name = 'model_invocations'
              and column_name = 'has_html'
        ) then
            alter table staging.model_invocations add column has_html boolean;
        end if;

        if to_regclass('staging.ix_model_invocations_started_at_summary') is null then
            execute 'create index ix_model_invocations_started_at_summary on staging.model_invocations using btree (started_at desc, provider, served_model, standard, status_code, decision_outcome, has_html)';
        end if;
    end if;

    if to_regclass('staging.ix_api_call_ledger_error_or_429_called_at') is null then
        execute 'create index ix_api_call_ledger_error_or_429_called_at on staging.api_call_ledger using btree (called_at desc) where (not ok or status_code = 429 or error is not null)';
    end if;
end $$;
