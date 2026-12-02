-- Append-only unadjusted cash dividends table for total-return backtests (#1121, #1996).
-- Catalog-guarded so boot replays under lock_timeout take zero locks.

do $$
declare
    div_rel oid := to_regclass('staging.market_dividends_daily');
    div_idx oid := to_regclass('staging.idx_market_dividends_daily_symbol_ex');
begin
    if div_rel is null then
        create table staging.market_dividends_daily (
            id bigserial primary key,
            symbol text not null,
            ex_date date not null,
            amount_per_share numeric not null check (amount_per_share > 0),
            currency text not null default 'USD',
            source text not null,
            transaction_time timestamptz not null,
            raw_ref text not null,
            recorded_at timestamptz not null default clock_timestamp()
        );
        div_rel := to_regclass('staging.market_dividends_daily');
    end if;

    if div_idx is null then
        create index idx_market_dividends_daily_symbol_ex
            on staging.market_dividends_daily (symbol, ex_date desc, recorded_at desc);
    end if;

    if div_rel is not null and not exists (
        select 1 from pg_trigger
        where tgrelid = div_rel and not tgisinternal and tgname = 'trg_market_dividends_daily_append_only'
    ) then
        create trigger trg_market_dividends_daily_append_only
            before delete or update on staging.market_dividends_daily
            for each row execute function raw.reject_mutation();
    end if;
end $$;
