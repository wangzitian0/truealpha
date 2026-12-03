# `common/factors` (`factors`)

## Purpose

The single pure computation package owning all seven research factor modules, Polars wide-panel expressions, and the Decimal point-in-time backtest simulation engine.

## Public Surface

- Modules 1–6 base factors (`factors.base.*`) and Module 7 three-tier composite (`factors.composite.three_tier_valuation`).
- Native `polars.Expr` wide-panel evaluator (`factors.panel`) and `FACTOR_REGISTRY`.
- Deterministic Decimal backtest simulator + corporate actions + walk-forward statistics (`factors.backtest.*`).

## Not here

- No database connections, SQL queries, `psycopg`, S3 access, or network calls.
- No entity-resolution SQL mutations or Postgres coordinate resolvers (`apps/data-engine`).
- No branching on raw vendor origins or importing `data_engine` / `llm_service` / `truealpha_runtime`.
