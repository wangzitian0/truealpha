-- Persist immutable parsed SEC annual-filing cover metadata for CoverRatioReader (#1959).
-- Guarded by to_regclass so boot replays take zero locks.

do $$
begin
    if to_regclass('staging.sec_filing_covers') is null then
        create table staging.sec_filing_covers (
            cik integer not null,
            accession text not null,
            parser_version text not null,
            form text not null,
            filing_date date not null,
            primary_document text not null,
            securities_json jsonb not null,
            titles_json jsonb not null,
            registrants_json jsonb not null,
            recorded_at timestamptz not null default clock_timestamp(),
            primary key (cik, accession, parser_version)
        );
    end if;
end $$;
