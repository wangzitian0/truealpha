#!/usr/bin/env bash
# The `start_command` of the verify job (ci-required.yml and app-images.yml): start the built images and return
# when they are healthy. COMPOSE_FILE and SERVICE_VERSION come from the reusable workflow.
set -euo pipefail

export ENVIRONMENT=ci
SECRET_KEY="$(openssl rand -hex 32)"
export SECRET_KEY

docker compose up -d --wait postgres s3
# "healthy" can precede the end of initdb: the init server answers pg_isready on its socket.
# It does not listen on TCP, so a TCP answer means that the migration chain is applied.
timeout 120 bash -c 'until docker compose exec -T postgres pg_isready -h 127.0.0.1 -U postgres -d truealpha; do sleep 2; done'
# Cloned before any service connects: a template database must have no other session.
docker compose exec -T postgres psql -U postgres -d postgres -v ON_ERROR_STOP=1 \
  -c "CREATE DATABASE truealpha_empty TEMPLATE truealpha;"

# One at a time: each llm-service boot applies db/roles.sql, which is state of the whole server.
docker compose up -d --wait --no-build app-web
docker compose up -d --wait --no-build app-web-empty

# The data-engine bytes that main publishes: the entrypoint the deploy runs is there, executable
# and the file of this commit (release-images.yml checks the same on its own build).
docker compose run --no-TTY --pull never --rm --entrypoint test data-engine -x /app/dagster-entrypoint.sh
docker compose run --no-TTY --pull never --rm --entrypoint cat data-engine /app/dagster-entrypoint.sh |
  cmp - apps/data-engine/dagster-entrypoint.sh

# Loads the Dagster definitions. No `--rm`: the reusable workflow reads the image of this exited
# container.
docker compose run --no-TTY --pull never data-engine
