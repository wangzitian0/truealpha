# Built from the REPO ROOT (build context = .) so the uv workspace can resolve
# the truealpha-factors path dependencies:
#   docker build -f apps/data-engine/Dockerfile .
#
# The image ships the exact reviewed `truealpha-data-engine` package as the two
# runtime roles the infra2 Staging/Production compose selects by command
# (truealpha/truealpha/20.data_engine/compose.yaml):
#   dagster-webserver -m data_engine.dagster_defs   (loopback-only UI)
#   dagster-daemon    run -m data_engine.dagster_defs   (sole recurring-run authority, #27)
# Both roles load the same digest-pinned image and the same `data_engine.dagster_defs`
# Definitions, so a schedule the daemon launches is the exact code the webserver renders.
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS uv_base
RUN cp "$(command -v uv)" /uv-bin && python3 -c "import os; os.utime('/uv-bin', (0, 0))"

FROM uv_base AS export
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY common/contracts/pyproject.toml ./common/contracts/pyproject.toml
COPY common/factors/pyproject.toml ./common/factors/pyproject.toml
COPY common/runtime/pyproject.toml ./common/runtime/pyproject.toml
COPY apps/data-engine/pyproject.toml ./apps/data-engine/pyproject.toml
COPY apps/llm-service/pyproject.toml ./apps/llm-service/pyproject.toml
RUN mkdir -p /out \
    && uv export --frozen --quiet --no-dev --no-header --no-annotate --no-emit-workspace \
        --no-emit-package infra2-sdk --package truealpha-data-engine \
        --output-file /out/requirements-thirdparty.txt \
    && uv export --frozen --quiet --no-dev --no-header --no-annotate --no-emit-workspace \
        --package truealpha-data-engine \
        --output-file /out/requirements-full.txt \
    && python3 -c 'import os, pathlib, re; pat = re.compile(r"^[^\s].*(?:\n[ \t]+.*)*", re.MULTILINE); tp = set(pat.findall(pathlib.Path("/out/requirements-thirdparty.txt").read_text(encoding="utf-8"))); sdk = [m for m in pat.findall(pathlib.Path("/out/requirements-full.txt").read_text(encoding="utf-8")) if m not in tp]; assert len(sdk) == 1 and sdk[0].startswith("infra2-sdk @ "), sdk; pathlib.Path("/out/requirements-sdk.txt").write_text(sdk[0] + "\n", encoding="utf-8"); os.utime("/out/requirements-thirdparty.txt", (0, 0)); os.utime("/out/requirements-sdk.txt", (0, 0))'

FROM uv_base AS wheels
WORKDIR /app
COPY common/contracts ./common/contracts
COPY common/factors ./common/factors
COPY common/runtime ./common/runtime
COPY apps/data-engine ./apps/data-engine
RUN --mount=type=cache,target=/root/.cache/uv \
    mkdir -p /wheels \
    && uv build --wheel --out-dir /wheels ./common/contracts \
    && uv build --wheel --out-dir /wheels ./common/factors \
    && uv build --wheel --out-dir /wheels ./common/runtime \
    && uv build --wheel --out-dir /wheels ./apps/data-engine \
    && python3 -c 'import glob, os; [os.utime(p, (0, 0)) for p in glob.glob("/wheels/*.whl")]'

FROM python:3.12-slim-bookworm AS runtime
WORKDIR /app
# psql: the schema check of the quality lane (`topt_baseline`, #1664) builds a reference database
# with the one applier `db/apply_migrations.sh`, as the llm-service image does at every boot.
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*
# Three content-addressed Python layers (#2100):
# 1) Third-party wheels (~196 MB): cache key depends only on /out/requirements-thirdparty.txt,
#    preserving the GHCR layer digest verbatim across code edits, test edits, and infra2-sdk bumps.
RUN --mount=type=bind,from=uv_base,source=/uv-bin,target=/usr/local/bin/uv \
    --mount=type=bind,from=export,source=/out/requirements-thirdparty.txt,target=/tmp/requirements-thirdparty.txt \
    --mount=type=cache,target=/root/.cache/uv \
    UV_PYTHON_DOWNLOADS=never uv venv --python /usr/local/bin/python3 /app/.venv \
    && UV_PYTHON_DOWNLOADS=never uv pip install --python /app/.venv/bin/python \
        --compile-bytecode --link-mode copy --no-deps --require-hashes \
        -r /tmp/requirements-thirdparty.txt
# 2) infra2-sdk wheel (~200 KB): re-runs only on SDK version bumps.
RUN --mount=type=bind,from=uv_base,source=/uv-bin,target=/usr/local/bin/uv \
    --mount=type=bind,from=export,source=/out/requirements-sdk.txt,target=/tmp/requirements-sdk.txt \
    --mount=type=cache,target=/root/.cache/uv \
    UV_PYTHON_DOWNLOADS=never uv pip install --python /app/.venv/bin/python \
        --compile-bytecode --link-mode copy --no-deps --require-hashes \
        -r /tmp/requirements-sdk.txt
# 3) Workspace wheels: re-runs on common/* or apps/data-engine edits.
RUN --mount=type=bind,from=uv_base,source=/uv-bin,target=/usr/local/bin/uv \
    --mount=type=bind,from=wheels,source=/wheels,target=/wheels \
    UV_PYTHON_DOWNLOADS=never uv pip install --python /app/.venv/bin/python \
        --compile-bytecode --link-mode copy --no-deps /wheels/*.whl
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp

# Dagster run/event/schedule metadata lives in the environment's Postgres
# `dagster` schema (README: "the dagster schema"), reached through
# DAGSTER_POSTGRES_URL, which the infra2 entrypoint exports from DATABASE_URL.
# DAGSTER_HOME must NOT be the mounted data volume (/var/lib/dagster) -- the
# empty volume would shadow a baked dagster.yaml -- so it points at an image
# path holding dagster.yaml, while dagster.yaml sends the local artifact base
# dir to the persistent /var/lib/dagster mount.
ENV DAGSTER_HOME=/opt/dagster
RUN mkdir -p /opt/dagster /var/lib/dagster && chown -R 10001:10001 /opt/dagster /var/lib/dagster
COPY apps/data-engine/dagster.yaml /opt/dagster/dagster.yaml

# The environment contract this image ships (#784, #759). Two readers, one file, at the
# repository path under /app -- the working directory this image already runs in:
#   * infra2's entrypoint boot-validates the process environment against it
#     (`infra2_sdk.config.assert_env`), which it could not do before because
#     the file was simply absent from this image, exactly as `apps/llm-service/Dockerfile`
#     ships its own;
#   * `data_engine.release_identity` fingerprints it into the release manifest id, so a
#     release that changes what the deployment must supply changes its identity.
COPY apps/data-engine/required-env.generated.json ./apps/data-engine/required-env.generated.json
# The migration set the release identity measures (#784). DDL is applied by the llm-service
# image's entrypoint, not here -- this image ships the files only so it can hash the schema
# it was built against, and so the ordered ids in a run's identity are the ones the artifact
# actually carries rather than a list written down somewhere. The schema check of the quality
# lane also applies the migrations, to a scratch database that it drops, through the same applier
# (#1664). It never applies them to the environment's own database. The applier refuses a chain
# without `roles.sql`, so the file stays in the image; the check swaps in an empty one, because
# roles are state of the whole server and the check writes nothing outside its scratch database.
COPY db/migrations ./db/migrations
COPY db/roles.sql ./db/roles.sql
COPY db/apply_migrations.sh ./db/apply_migrations.sh

# The deployment entrypoint (Refs wangzitian0/infra2#1822). infra2's compose runs
# `/bin/sh /app/dagster-entrypoint.sh <command>`, so the image carries the script and no
# bind mount from the infra2 checkout is needed. The bytes equal the infra2 copy: the script reads
# only /secrets/.env and `apps/data-engine/required-env.generated.json` under WORKDIR /app.
COPY --chmod=0755 apps/data-engine/dagster-entrypoint.sh /app/dagster-entrypoint.sh
ARG GIT_COMMIT_SHA=unknown
ENV GIT_COMMIT_SHA=${GIT_COMMIT_SHA}

USER 10001:10001

# Default to the webserver role; the compose pins each role's command explicitly.
EXPOSE 3001
CMD ["dagster-webserver", "-m", "data_engine.dagster_defs", "--host", "127.0.0.1", "--port", "3001"]
