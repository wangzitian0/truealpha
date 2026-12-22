#!/usr/bin/env bash
# The `journey_command` of the verify job (ci-required.yml and app-images.yml): seed the stack that
# scripts/app_images_start.sh started, walk it in a browser (populated and empty, as
# .github/workflows/ci-web.yml does) and write the JUnit report to $JOURNEY_JUNIT.
set -euo pipefail

: "${JOURNEY_JUNIT:?}" "${JOURNEY_ARTIFACTS:?}"
cd "$(dirname "$0")/.."

# Installed here, after the image build, so that no build context holds them.
scripts/ci_retry_uv.sh --package truealpha-llm-service --frozen
(cd apps/app-web && bun install --frozen-lockfile && bunx playwright install --only-shell chromium)

E2E_PASSWORD="$(openssl rand -hex 24)"
echo "::add-mask::$E2E_PASSWORD"
export E2E_PASSWORD
# The published ports and local credentials of docker-compose.yml.
export S3_ENDPOINT=http://127.0.0.1:9000 S3_ACCESS_KEY=s3local S3_SECRET_KEY=s3_local_secret
export S3_BUCKET=truealpha-raw S3_REGION=us-east-1
database=postgresql://postgres:postgres@127.0.0.1:55432
seed=(uv run --package truealpha-llm-service python apps/llm-service/scripts/seed_e2e_fixture.py)
DATABASE_URL="$database/truealpha" "${seed[@]}"
DATABASE_URL="$database/truealpha_empty" "${seed[@]}" --principals-only

export TA_EMAIL=admin@e2e.invalid TA_MEMBER_EMAIL=member@e2e.invalid TA_PASSWORD="$E2E_PASSWORD"
populated_log="$JOURNEY_ARTIFACTS/walk-populated.log"
empty_log="$JOURNEY_ARTIFACTS/walk-empty.log"
APP_URL=http://127.0.0.1:3000 TA_DATA_STATE=populated TA_REQUIRE_ALL_DYNAMIC=1 \
  node apps/app-web/e2e/walk-tree.mjs >"$populated_log" 2>&1 &
populated_walk=$!
APP_URL=http://127.0.0.1:3001 TA_DATA_STATE=empty \
  node apps/app-web/e2e/walk-tree.mjs >"$empty_log" 2>&1 &
empty_walk=$!

populated_rc=0
wait "$populated_walk" || populated_rc=$?
empty_rc=0
wait "$empty_walk" || empty_rc=$?

for log in "$populated_log" "$empty_log"; do
  echo "::group::$(basename "$log")"
  cat "$log"
  echo "::endgroup::"
done

python3 -I scripts/walk_junit.py --junit "$JOURNEY_JUNIT" \
  --walk populated "$populated_log" "$populated_rc" \
  --walk empty "$empty_log" "$empty_rc"
