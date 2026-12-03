#!/bin/sh
set -eu

# Tests set SECRETS_ENV_FILE. A deployment never sets it, so the default is the Vault mount.
secrets_file="${SECRETS_ENV_FILE:-/secrets/.env}"
max_wait=60
waited=0
while [ ! -s "$secrets_file" ] && [ "$waited" -lt "$max_wait" ]; do
  sleep 2
  waited=$((waited + 2))
done
[ -s "$secrets_file" ] || { echo "FATAL: Vault secrets were not rendered after ${max_wait}s"; exit 1; }

set -a
# shellcheck source=/dev/null
. "$secrets_file"
set +a

export DAGSTER_POSTGRES_URL="${DATABASE_URL}?options=-csearch_path%3Ddagster"

# Boot validation (#1210). Refuse to start when the process lacks a deployed-required variable
# or any variable marked required in the manifest. Checks names only and never prints values.
python -c "
from infra2_sdk.config import EnvironmentManifest, assert_env
DEPLOYED_REQUIRED = frozenset({
    'ENVIRONMENT', 'GIT_COMMIT_SHA', 'S3_ENDPOINT', 'RELEASE_ID',
    'IMAGE_DIGEST', 'CONFIGURATION_SHA256', 'CAPTURE_APPROVED_BY', 'SEC_USER_AGENT',
})
m = EnvironmentManifest.from_file('apps/data-engine/required-env.generated.json')
m = m.model_copy(update={'fields': tuple(
    f.model_copy(update={'required': True}) if f.env in DEPLOYED_REQUIRED else f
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
        import psycopg
        with psycopg.connect(db_url, connect_timeout=3, autocommit=True) as conn:
            conn.execute(
                'insert into ops.data_engine_boot_heartbeats (git_sha, image_digest) values (%s, %s)',
                (git_sha, image_digest),
            )
    except Exception as exc:
        print(f'warning: could not record data-engine boot heartbeat: {type(exc).__name__}', file=sys.stderr)
" || true

exec "$@"
