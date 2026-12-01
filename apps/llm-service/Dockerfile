# Built from the REPO ROOT (build context = .) so the uv workspace can resolve
# workspace path dependencies:
#   docker build -f apps/llm-service/Dockerfile .
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS deps
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
COPY common/contracts/pyproject.toml ./common/contracts/pyproject.toml
COPY common/factors/pyproject.toml ./common/factors/pyproject.toml
COPY common/runtime/pyproject.toml ./common/runtime/pyproject.toml
COPY apps/llm-service/pyproject.toml ./apps/llm-service/pyproject.toml
# data-engine and factors are workspace members referenced by uv.lock; stub pyprojects
# satisfy the resolver without pulling their dependencies into this image.
COPY apps/data-engine/pyproject.toml ./apps/data-engine/pyproject.toml
RUN mkdir -p apps/data-engine/src/data_engine common/factors/src/factors \
    && touch apps/data-engine/src/data_engine/__init__.py common/factors/src/factors/__init__.py
# Install third-party dependencies into .venv. This layer stays cached across code edits.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace --package truealpha-llm-service

# The workspace packages go into the same venv in a second stage. The runtime stage takes the
# third-party venv of `deps` as one layer and /venv-overlay of this stage as a second layer.
# A source edit then changes the second layer only (#1975).
FROM deps AS build
COPY common/contracts ./common/contracts
COPY common/runtime ./common/runtime
COPY apps/llm-service ./apps/llm-service
# --no-editable: install workspace packages as built wheels so the venv is
# self-contained and survives being copied into the runtime stage.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package truealpha-llm-service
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
# Two layers make /app/.venv: the third-party packages here, then the workspace packages after
# the psql layer. The first layer and the psql layer keep their digests while the build cache
# holds the `deps` stage, so a deployment host does not pull them again at each release (#1975).
COPY --from=deps /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
# psql: apply_migrations.sh below shells out to it (same `-v ON_ERROR_STOP=1 -f`
# semantics as Makefile's db-migrate target and ci-db.yml — proven, not reinvented).
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /venv-overlay/ /app/.venv/
# Schema DDL is app-owned (db/migrations/*.sql + db/roles.sql, idempotent) but has no
# in-container runner elsewhere yet (#428) — bake it into this image so a boot can apply
# it via $DATABASE_URL, whether that points at a preview's ephemeral DB or the real
# staging/prod truealpha-postgres.
COPY db/migrations ./db/migrations
COPY db/roles.sql ./db/roles.sql
COPY db/apply_migrations.sh ./db/apply_migrations.sh
# The environment manifest the service validates its process environment against at boot
# (#759, llm_service.main.ENV_MANIFEST_PATH): the repository path under /app, the working
# directory the entrypoint already relies on for ./db/apply_migrations.sh.
COPY apps/llm-service/required-env.generated.json ./apps/llm-service/required-env.generated.json
EXPOSE 8000
# NOTE: infra2's compose overrides this CMD with an inline entrypoint, so what
# runs in staging/production is NOT this line. Proxy-header and root-path
# handling therefore lives in the app (llm_service/main.py) where it ships with
# the code — a first attempt put uvicorn flags here, merged, deployed, and
# changed nothing.
CMD ["sh", "-c", "sh ./db/apply_migrations.sh && exec uvicorn llm_service.main:app --host 0.0.0.0 --port 8000"]
