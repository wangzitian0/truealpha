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

# Persist boot identity immediately so /api/health sees the new data-engine SHA without waiting
# 50-85s for a Dagster sensor tick (#1982). Fail soft if DB is unreachable or not migrated yet.
python -c "
import os, sys
git_sha = (os.environ.get('GIT_COMMIT_SHA') or '').strip()
db_url = (os.environ.get('DATABASE_URL') or '').strip()
if git_sha and db_url:
    image_digest = (os.environ.get('IMAGE_DIGEST') or '').strip()
    try:
        from infra2_sdk.storage import Postgres
        with Postgres(url=db_url, connect_timeout=3.0).connect(autocommit=True) as conn:
            conn.execute(
                'insert into ops.data_engine_boot_heartbeats (git_sha, image_digest) values (%s, %s)',
                (git_sha, image_digest),
            )
    except Exception as exc:
        print(f'warning: could not record data-engine boot heartbeat: {type(exc).__name__}', file=sys.stderr)
" || true

exec "$@"
