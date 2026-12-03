# `apps/app-web`

## Purpose

Zero-database Next.js App Router frontend rendering the `/research/*` and `/admin/*` worlds exclusively from `apps/llm-service` OpenAPI 3.1 endpoints (`docs/service-surface.md`).

## Public Surface

- Generated OpenAPI schema & TypeScript contract (`openapi.json`, `src/client/openapi.generated.ts`, `src/client/api.ts`).
- Two-world UI routes under `src/app/research/*` and `src/app/admin/*` plus server cookie session helpers under `src/server/auth/*`.

## Not here

- No Postgres drivers (`pg`), S3 SDKs, JWT signing libraries (`jose`), or backend SQL queries.
- No business/factor formulas or client-derived confidence band thresholds (`src/contracts/*.generated.ts`).
- No raw component `fetch("/api/v1/...")` calls bypassing `src/client/api.ts`.
