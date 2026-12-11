#!/bin/sh
set -eu

# Tests set SECRETS_ENV_FILE; infra2 x-vault already renders /secrets/.env before exec.
secrets_file="${SECRETS_ENV_FILE:-/secrets/.env}"
[ -s "$secrets_file" ] || { echo "FATAL: Vault secrets file missing or empty ($secrets_file)"; exit 1; }

set -a
# shellcheck source=/dev/null
. "$secrets_file"
set +a

case "$DATABASE_URL" in
    *\?*) export DAGSTER_POSTGRES_URL="${DATABASE_URL}&options=-csearch_path%3Ddagster" ;;
    *)    export DAGSTER_POSTGRES_URL="${DATABASE_URL}?options=-csearch_path%3Ddagster" ;;
esac

# Boot validation (#1210). Refuse to start when a deployed-required or manifest-required
# variable is missing or blank. Checks names only and never prints values.
python -c "
import os
from infra2_sdk.config import EnvironmentTier, assert_env, resolve_tier
raw = (os.environ.get('ENVIRONMENT') or '').strip()
try:
    tier = resolve_tier(raw) if raw else EnvironmentTier.PRODUCTION
except ValueError:
    tier = EnvironmentTier.PRODUCTION
if tier in {EnvironmentTier.LOCAL_DEV, EnvironmentTier.LOCAL_TEST, EnvironmentTier.GITHUB_CI}:
    tier = EnvironmentTier.PRODUCTION
assert_env('apps/data-engine/required-env.generated.json', tier=tier)
"

exec "$@"
