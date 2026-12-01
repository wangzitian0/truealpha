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
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS deps
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
COPY common/contracts/pyproject.toml ./common/contracts/pyproject.toml
COPY common/factors/pyproject.toml ./common/factors/pyproject.toml
COPY common/runtime/pyproject.toml ./common/runtime/pyproject.toml
COPY apps/data-engine/pyproject.toml ./apps/data-engine/pyproject.toml
COPY apps/llm-service/pyproject.toml ./apps/llm-service/pyproject.toml
# Install third-party dependencies into .venv. This layer stays cached across code edits.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace --package truealpha-data-engine

# The workspace packages go into the same venv in a second stage. The runtime stage takes the
# third-party venv of `deps` as one layer and /venv-overlay of this stage as a second layer.
# A source edit then changes the second layer only (#1975).
FROM deps AS build
COPY common/contracts ./common/contracts
COPY common/factors ./common/factors
COPY common/runtime ./common/runtime
COPY apps/data-engine ./apps/data-engine
# --no-editable: install workspace packages as built wheels so the venv is
# self-contained and survives being copied into the runtime stage.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package truealpha-data-engine
# /venv-overlay gets each venv entry that is new, and each regular file that differs from the
# `deps` venv in mode, size, modification time or content. A directory or a symlink that is in
# both venvs is compared by type, mode and link target only: a change of its modification time or
# of its owner alone is not copied. Each overlay directory gets the mode and the times of the
# same directory in the full venv. The build fails when the second sync deleted an entry, or
# changed the type, the mode or the link target of a directory or a symlink: the overlay COPY of
# the runtime stage cannot express that.
RUN --mount=type=bind,from=deps,source=/app/.venv,target=/deps-venv \
    python3 - /deps-venv /app/.venv /venv-overlay <<'PY'
import filecmp, os, shutil, stat, sys, time

deps, full, out = sys.argv[1:]
start, entries, size = time.monotonic(), 0, 0


def shape(path):
    st = os.lstat(path)
    return stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode), os.readlink(path) if stat.S_ISLNK(st.st_mode) else ""


def same_file(a, b):
    sa, sb = os.lstat(a), os.lstat(b)
    same_stat = (sa.st_mode, sa.st_size, sa.st_mtime_ns) == (sb.st_mode, sb.st_size, sb.st_mtime_ns)
    return same_stat and filecmp.cmp(a, b, shallow=False)


for root, dirs, files in os.walk(deps):
    for name in dirs + files:
        rel = os.path.relpath(os.path.join(root, name), deps)
        if not os.path.lexists(os.path.join(full, rel)):
            sys.exit(f"venv overlay: {rel} is only in the deps venv; a COPY cannot delete it")

os.makedirs(out)
for root, dirs, files in os.walk(full):
    for name in dirs + files:
        src = os.path.join(root, name)
        rel = os.path.relpath(src, full)
        old, new = os.path.join(deps, rel), os.path.join(out, rel)
        mode = os.lstat(src).st_mode
        if os.path.lexists(old):
            if stat.S_ISREG(mode) and stat.S_ISREG(os.lstat(old).st_mode):
                if same_file(src, old):
                    continue
            elif shape(src) == shape(old):
                continue
            else:
                sys.exit(f"venv overlay: {rel} changed its type, mode or link target; a COPY cannot express it")
        if stat.S_ISDIR(mode):
            os.makedirs(new, exist_ok=True)
        elif stat.S_ISREG(mode) or stat.S_ISLNK(mode):
            os.makedirs(os.path.dirname(new), exist_ok=True)
            shutil.copy2(src, new, follow_symlinks=False)
            size += os.lstat(new).st_size
        else:
            sys.exit(f"venv overlay: {rel} is not a file, a directory or a symlink")
        entries += 1

for root, _dirs, _files in os.walk(out):
    shutil.copystat(os.path.join(full, os.path.relpath(root, out)), root)
print(f"venv overlay: {entries} entries, {size / 1e6:.2f} MB, compared in {time.monotonic() - start:.1f} s")
PY

FROM python:3.12-slim-bookworm AS runtime
WORKDIR /app
# psql: the schema check of the quality lane (`topt_baseline`, #1664) builds a reference database
# with the one applier `db/apply_migrations.sh`, as the llm-service image does at every boot.
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*
# Two layers make /app/.venv: the third-party packages, then the workspace packages. The first
# layer keeps its digest while the build cache holds the `deps` stage, so a deployment host
# does not pull it again at each release (#1975).
COPY --from=deps /app/.venv /app/.venv
COPY --from=build /venv-overlay/ /app/.venv/
ENV PATH="/app/.venv/bin:$PATH"

# Dagster run/event/schedule metadata lives in the environment's Postgres
# `dagster` schema (README: "the dagster schema"), reached through
# DAGSTER_POSTGRES_URL, which the infra2 entrypoint exports from DATABASE_URL.
# DAGSTER_HOME must NOT be the mounted data volume (/var/lib/dagster) -- the
# empty volume would shadow a baked dagster.yaml -- so it points at an image
# path holding dagster.yaml, while dagster.yaml sends the local artifact base
# dir to the persistent /var/lib/dagster mount.
ENV DAGSTER_HOME=/opt/dagster
RUN mkdir -p /opt/dagster /var/lib/dagster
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

# Default to the webserver role; the compose pins each role's command explicitly.
EXPOSE 3001
CMD ["dagster-webserver", "-m", "data_engine.dagster_defs", "--host", "127.0.0.1", "--port", "3001"]
