# `apps/llm-service` (`llm_service`)

## Purpose

Unified FastAPI OpenAPI 3.1 REST (`/api/v1/*`), Streamable HTTP MCP (`/mcp/`), and server-derived `AccessContext` gateway across the 7 backend domains (`docs/service-surface.md`).

## Public Surface

- Routers under `llm_service.api.v1.*` and domain MCP modules under `llm_service.mcp*`.
- Domain services under `llm_service.services.*` backed by shared `services/_mart.py` and role-scoped Postgres pools + S3 storage.

## Not here

- No factor calculations, Polars expressions, or backtest simulation (`common/factors`).
- No scheduled vendor ingestion, entity minting, or raw/staging financial writes (`apps/data-engine`).
- No cross-domain sibling service imports or raw client SQL execution.
