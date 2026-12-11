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

# Boot validation (#1210). Refuse to start when the process lacks a deployed-required variable
# or any variable marked required in the manifest. Checks names only and never prints values.
python -c "
from infra2_sdk.config import EnvironmentField, EnvironmentManifest, assert_env
DEPLOYED_REQUIRED = frozenset({
    'ENVIRONMENT', 'GIT_COMMIT_SHA', 'DATABASE_URL', 'S3_ENDPOINT', 'S3_ACCESS_KEY', 'S3_SECRET_KEY',
    'RELEASE_ID', 'IMAGE_DIGEST', 'CONFIGURATION_SHA256', 'CAPTURE_APPROVED_BY', 'SEC_USER_AGENT',
})
m = EnvironmentManifest.from_file('apps/data-engine/required-env.generated.json')
m = m.model_copy(update={'fields': tuple(
    EnvironmentField.model_validate({**f.model_dump(), 'required': True, 'empty_ok': False, 'has_default': False})
    if f.env in DEPLOYED_REQUIRED else f
    for f in m.fields
)})
assert_env(m)
"

exec "$@"
