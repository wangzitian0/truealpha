-- Indexes eliminating sequential scans on Admin DataHub hot queries (refs #2014).

create index if not exists ix_raw_fetches_source_recorded_at
    on raw.fetches using btree (source, recorded_at desc);

create index if not exists ix_model_invocations_started_at
    on staging.model_invocations using btree (started_at desc);

create index if not exists ix_oracle_outcomes_run_kind_period_subj_field
    on mart.oracle_outcomes using btree (
        run_id,
        oracle_kind,
        period,
        subject_id,
        field,
        compared_at desc,
        recorded_at desc,
        outcome_id desc
    );

create index if not exists ix_oracle_outcomes_disagree_lookup
    on mart.oracle_outcomes using btree (
        run_id,
        oracle_kind,
        period,
        subject_id,
        field,
        compared_at desc,
        recorded_at desc,
        outcome_id desc
    )
    where (result = 'disagree'::text);

create index if not exists ix_api_call_ledger_kline_7d
    on staging.api_call_ledger using btree (called_at desc, source, fetch_key)
    where (endpoint = 'request_history_kline'::text and ok and fetch_key is not null);

do $$
begin
    if exists (
        select 1
        from pg_class
        where oid = to_regclass('ops.output_invariant_results')
          and relkind = 'r'
    ) then
        execute '
            create index if not exists ix_output_invariant_results_invariant_checked
                on ops.output_invariant_results using btree (invariant_id, checked_at desc, result_id desc)
        ';
    end if;
end $$;
