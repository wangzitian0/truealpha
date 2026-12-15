# Built from the REPO ROOT (build context = .) so the uv workspace can resolve
# workspace path dependencies:
#   docker build -f apps/llm-service/Dockerfile .
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS deps-thirdparty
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
# Install third-party dependencies (excluding infra2-sdk) into .venv. This layer stays
# cached across infra2-sdk bumps and workspace code edits (#2100).
RUN uv export --frozen --no-dev --no-emit-workspace --package truealpha-llm-service -o /tmp/requirements-all.txt \
    && uv export --frozen --no-dev --no-emit-workspace --no-emit-package infra2-sdk --package truealpha-llm-service -o /tmp/requirements-thirdparty.txt \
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
COPY common/runtime ./common/runtime
COPY apps/llm-service ./apps/llm-service
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --python /app/.venv/bin/python --no-deps ./common/contracts ./common/runtime ./apps/llm-service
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
# psql: apply_migrations.sh below shells out to it (same `-v ON_ERROR_STOP=1 -f`
# semantics as Makefile's db-migrate target and ci-db.yml — proven, not reinvented).
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*
# Three layers make /app/.venv: third-party packages, infra2-sdk, then the workspace packages.
# Unchanged earlier layers and the psql layer keep their digests while the build cache holds
# `deps-thirdparty` and `deps`, so a deployment host does not pull them again at each release (#1975, #2100).
COPY --from=deps-thirdparty /app/.venv /app/.venv
COPY --from=deps /sdk-overlay/ /app/.venv/
COPY --from=build /venv-overlay/ /app/.venv/
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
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
USER 65532:65532
EXPOSE 8000
# NOTE: infra2's compose overrides this CMD with an inline entrypoint, so what
# runs in staging/production is NOT this line. Proxy-header and root-path
# handling therefore lives in the app (llm_service/main.py) where it ships with
# the code — a first attempt put uvicorn flags here, merged, deployed, and
# changed nothing.
CMD ["sh", "-c", "sh ./db/apply_migrations.sh && exec python -m llm_service.main"]
