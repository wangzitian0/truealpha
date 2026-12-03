# Service Surface — URL-as-Hub Architecture (`apps/llm-service` & `apps/app-web`)

The URL space is the single structural spine tying Web UI, OpenAPI 3.1 REST, MCP tools, and domain services into MECE slices (`#1748`, `#1999`).

## 1. Seven Backend API Domains

Every endpoint on `apps/llm-service` belongs to exactly one of seven domains:

| Domain | Prefix | Ownership | Role Floor |
|---|---|---|---|
| `panel` | `/api/v1/panel/*` | Governed universe overviews, wide-panel cell coverage, Treasury macro curve | Authenticated (`member`+) |
| `strategy` | `/api/v1/strategy/*` | Governed strategy rankings, backtest runs/details, research backtest trigger | `member`+ (`POST /backtests/trigger` admin only) |
| `entities` | `/api/v1/entities/*` | Single-segment entity detail (`/{issuer_id}`), ETF holdings, themes, trace, modules 3–4 | Authenticated (`member`+) |
| `library` | `/api/v1/library/*` | Research reports, Xiaohongshu card export, owner-scoped document CRUD | Authenticated (`member`+; RLS owner-bound) |
| `auth` | `/api/v1/auth/*` | Password login, logout, current session inspection | Public (`session` inspects caller) |
| `admin` | `/api/v1/admin/*` | Operational telemetry, DataHub facts + diff, settings, head rollback, operational triggers | `administrator` (router `Depends(require_admin)`) |
| `system` | `/health` | Readiness + Data Engine identity/pointer/verdict summary | Public probe |

## 2. REST <-> MCP 1:1 Parity Invariant

- Every research/operational MCP tool name MUST equal the corresponding OpenAPI `operation_id` (`library_document_create`, `admin_ops_snapshot`, `admin_datahub_facts`, etc.).
- Both OpenAPI handlers (`api/v1/<domain>.py`) and MCP tool modules (`mcp/<domain>.py`) call only their matching `llm_service.services.<domain>_service` module.
- Shared `mart` read helpers live in `llm_service.services._mart`; sibling research domain services (`panel`, `strategy`, `entities`, `library`) keep zero cross-imports (`test_package_import_dag.py`).
- Frozen HTTP-only allow-list (excluded from MCP tool exposure): `auth` endpoints (`/api/v1/auth/*`), `DELETE /api/v1/library/documents/{document_id}`, `POST /api/v1/admin/head-rollback`, `POST /api/v1/admin/triggers`, `GET /api/v1/admin/settings`, and `/health`.

## 3. Two-World UI Mapping (`apps/app-web`)

- `/research/*` groups the four research read domains (`rankings`, `coverage`, `macro`, `themes`, `holdings`, `entities/[id]`, `trace`, `backtest`, `library`) into an authenticated member workspace.
- `/admin/*` isolates `admin` operations (`ops`, `datahub`, `settings`, operational triggers, head rollback) behind server-verified `administrator` checks without redirecting members into a `/login` loop.
- All frontend HTTP calls route through `apps/app-web/src/client/api.ts` bound to `src/client/openapi.generated.ts` (`paths` + `components`).

## Not here

- No factor formulas, Polars expressions, or Decimal simulation logic (belongs in `common/factors`).
- No direct vendor HTTP calls, raw ingestion, or Dagster scheduling (belongs in `apps/data-engine`).
- No Postgres SQL drivers, S3 SDKs, or business calculations inside `apps/app-web`.
- No unauthenticated `/api/v1/*` research/admin routes or client-supplied tenant/principal overrides (`AccessContext` derives server-side only).
