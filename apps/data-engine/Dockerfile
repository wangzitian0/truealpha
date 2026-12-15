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
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS deps-thirdparty
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
COPY common/contracts/pyproject.toml ./common/contracts/pyproject.toml
COPY common/factors/pyproject.toml ./common/factors/pyproject.toml
COPY common/runtime/pyproject.toml ./common/runtime/pyproject.toml
COPY apps/data-engine/pyproject.toml ./apps/data-engine/pyproject.toml
COPY apps/llm-service/pyproject.toml ./apps/llm-service/pyproject.toml
# Install third-party dependencies (excluding infra2-sdk) into .venv. This layer stays
# cached across infra2-sdk bumps and workspace code edits (#2100).
RUN uv export --frozen --no-dev --no-emit-workspace --package truealpha-data-engine -o /tmp/requirements-all.txt \
    && uv export --frozen --no-dev --no-emit-workspace --no-emit-package infra2-sdk --package truealpha-data-engine -o /tmp/requirements-thirdparty.txt \
    && uv venv /app/.venv
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /app/.venv/bin/python --no-deps --require-hashes -r /tmp/requirements-thirdparty.txt

# Second stage installs only infra2-sdk on top of deps-thirdparty and computes /sdk-overlay.
FROM deps-thirdparty AS deps
RUN python3 -c 'import pathlib; \
    all_lines = [l for l in pathlib.Path("/tmp/requirements-all.txt").read_text().splitlines() if l.strip() and not l.startswith("#")]; \
    tp_lines = [l for l in pathlib.Path("/tmp/requirements-thirdparty.txt").read_text().splitlines() if l.strip() and not l.startswith("#")]; \
    split = lambda ls: [b for i, l in enumerate(ls) if not l[0].isspace() for b in ["\n".join(ls[i:next((j for j in range(i + 1, len(ls)) if not ls[j][0].isspace()), len(ls))])]]; \
    tp = set(split(tp_lines)); \
    sdk = [b for b in split(all_lines) if b not in tp]; \
    pathlib.Path("/tmp/requirements-sdk.txt").write_text("\n".join(sdk) + ("\n" if sdk else ""))' \
    && test -s /tmp/requirements-sdk.txt
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /app/.venv/bin/python --no-deps --require-hashes -r /tmp/requirements-sdk.txt
RUN --mount=type=bind,from=deps-thirdparty,source=/app/.venv,target=/thirdparty-venv \
    --mount=type=bind,source=scripts/build_venv_overlay.py,target=/tmp/build_venv_overlay.py \
    python3 /tmp/build_venv_overlay.py /thirdparty-venv /app/.venv /sdk-overlay

# Third stage installs only local workspace packages as built wheels and computes /venv-overlay.
# A source edit then changes the third runtime COPY layer only (#1975, #2100).
FROM deps AS build
COPY common/contracts ./common/contracts
COPY common/factors ./common/factors
COPY common/runtime ./common/runtime
COPY apps/data-engine ./apps/data-engine
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /app/.venv/bin/python --no-deps ./common/contracts ./common/factors ./common/runtime ./apps/data-engine
# /venv-overlay gets each venv entry that is new, and each regular file that differs from the
# `deps` venv in mode, size, modification time or content. A directory or a symlink that is in
# both venvs is compared by type, mode and link target only: a change of its modification time or
# of its owner alone is not copied. Each overlay directory gets the mode and the times of the
# same directory in the full venv. The build fails when the install deleted an entry, or
# changed the type, the mode or the link target of a directory or a symlink: the overlay COPY of
# the runtime stage cannot express that.
RUN --mount=type=bind,from=deps,source=/app/.venv,target=/deps-venv \
    --mount=type=bind,source=scripts/build_venv_overlay.py,target=/tmp/build_venv_overlay.py \
    python3 /tmp/build_venv_overlay.py /deps-venv /app/.venv /venv-overlay

FROM python:3.12-slim-bookworm AS runtime
WORKDIR /app
# psql: the schema check of the quality lane (`topt_baseline`, #1664) builds a reference database
# with the one applier `db/apply_migrations.sh`, as the llm-service image does at every boot.
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*
# Three layers make /app/.venv: third-party packages, infra2-sdk, then the workspace packages.
# Unchanged earlier layers keep their digests while the build cache holds `deps-thirdparty` and
# `deps`, so a deployment host does not pull them again at each release (#1975, #2100).
COPY --from=deps-thirdparty /app/.venv /app/.venv
COPY --from=deps /sdk-overlay/ /app/.venv/
COPY --from=build /venv-overlay/ /app/.venv/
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

USER 10001:10001

# Default to the webserver role; the compose pins each role's command explicitly.
EXPOSE 3001
CMD ["dagster-webserver", "-m", "data_engine.dagster_defs", "--host", "127.0.0.1", "--port", "3001"]
