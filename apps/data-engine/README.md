# `apps/data-engine` (`data_engine`)

## Purpose

Dagster orchestration root, quota-gated vendor capture adapters, multi-source reconciliation/calibration runners, entity resolution, and `mart` materialization pipelines.

## Public Surface

- `data_engine.dagster_defs` (composition root, scheduled lanes, and manual trigger sensors).
- `data_engine.sources.*` & `data_engine.datahub.*` (capacity-gated SEC, N-PORT, OpenFIGI, Yahoo, Twelve Data, U.S. Treasury, Moomoo read-only quote, and LLM extraction runners).

## Not here

- No HTTP API servers, cookie authentication, or browser/MCP request handling (`apps/llm-service`).
- No reimplemented factor math or portfolio return logic outside `common/factors`.
- No Moomoo trading, order placement, or unbudgeted external API calls bypassing `api_call_ledger`.
