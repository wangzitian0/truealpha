# `common/contracts` (`truealpha_contracts`)

## Purpose

Lowest-level pure Pydantic v2 contract package owning JSON/DTO schemas, enumerations, trading-calendar primitives, universe/environment/strategy registries, and runtime port interfaces.

## Public Surface

- Normalized financial, market, guidance, entity, and strategy DTOs (`truealpha_contracts.*`).
- Checked-in JSON registries (`environment_contract.v1.json`, `confidence_bands.v1.json`, `registries.v1.json`, strategy definitions).
- Conformance exporters (`common/contracts/conformance/export_*.py`) keeping TS constants in `apps/app-web` synchronized.

## Not here

- No Postgres drivers (`psycopg`), S3 SDKs (`boto3`), HTTP clients (`httpx`), or `urllib.request`.
- No factor calculations, Polars expressions, or backtest execution (`common/factors`).
- No Dagster assets, vendor scrapers, or FastAPI routes.
