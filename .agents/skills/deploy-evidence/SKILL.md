---
name: deploy-evidence
description: TrueAlpha Deploy Evidence & Release Proof Guard. Verifies Staging and Production deployments on real captured data after release promotion.
---

# TrueAlpha Deploy Evidence & Release Guard

> **Core Axiom (`AGENTS.md` Rule 6 & `close` skill)**:
> *"A sub-issue closes after Stage 1 merge and a passing `smoke` reality probe (`ws-delivery-status --assert-complete --reality-probe`, with real captured data whenever testing Staging/Production); `infra2` `release-train` handles Staging verification on real captured data and reopens on regression."*

## 1. When to Activate This Skill
- When auditing Stage 2 Staging verification or Stage 3 Production promotion evidence for a `vX.Y.Z` release tag.
- When confirming deployed execution paths and real captured Postgres `mart` rows.
- Never use this skill to block Stage 1 sub-issue closure that already passed its `smoke` reality probe; it gates deployment and Staging/Production claims.

## 2. The Verification Protocol (Step-by-Step)

### Step 1: Release Workflow, Health & Image Digest Check (L0–L2 SSOT)
For L0–L2 deployment, workflow, and container image digest verification (`reconcile-iac-inputs.yml`, `deploy.yml`, container image digests), run the shared `infra2/deploy-evidence` skill protocol rather than duplicating host-specific CLI checks here.
Confirm the target release tag (`vX.Y.Z`) and commit SHA are served in the target environment.

### Step 2: Dagster & Runtime Liveness Proof
Confirm live service health (`git_sha`, `data_engine_git_sha`, and non-stale `governed_pointers` in `/api/health`) and verify daemon container status/PostgreSQL heartbeat (do NOT run `dagster-daemon liveness-check`, which spawns a heavy cold CLI start).

### Step 3: Deployed Execution & Authenticated UI Proof
Verify that the capability was invoked via a deployed path reachable from `dagster_defs.py` or a deployed service/App entrypoint, and inspect the live Staging UI (authenticated via 1Password `/admin`, `/admin/datahub`, `/research/rankings`, `/research/coverage`, `/research/entities/[id]`, `/research/trace?issuer_id=...`) plus SigNoz/OpenPanel telemetry:
- **For DataHub/Ingestion**: The Dagster job ticked under daemon or sensor, writing to `mart.served_head`.
- **For Web/API**: Authenticated HTTP 200 responses with non-empty data, typed badges/reason pills, and zero `/api/v1/* >= 400` errors on the live domain (`truealpha-staging.truealpha.club` / `truealpha.club`).
- **For Factors**: Factor outputs materialized into `mart` tables and readable via `mart_readonly`.

### Step 4: Real-Data Row & Invariant Assertion
Never use `*_fixture` outputs as completion evidence!
Query the actual database (`mart.served_head`, `ops.nightly_verdicts`, and `ops.output_invariant_results`):
```sql
-- Assert real served heads and nightly verdicts exist in the live database
SELECT universe_id, run_id, advanced_at, freshness, availability
FROM mart.served_head
ORDER BY advanced_at DESC;

SELECT check_name, ran_at, ok, summary
FROM ops.nightly_verdicts
ORDER BY ran_at DESC
LIMIT 10;
```

## 3. Red Lines (Instant Rejection)
- ❌ Claiming Staging or Production deployment from a `main` merge without matching release proof: **REJECT DEPLOYMENT EVIDENCE**.
- ❌ Green tests using fixture data or mocked responses cited as Staging/Production proof: **REJECT DEPLOYMENT EVIDENCE**.
- ❌ Output says `unavailable`, `unsourced`, or returns a sentinel placeholder / hardcoded confidence stamp (`0.85`, `0.92`, `1.00`) without an explicit scope demotion note (a real computed value with a `low_confidence` continuous score is valid and counts as produced): **REJECT DEPLOYMENT EVIDENCE**.
- ❌ Standing checks supply parameters that deployed callers omit (#284): **REJECT EVIDENCE**.
