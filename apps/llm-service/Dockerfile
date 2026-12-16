# Built from the REPO ROOT (build context = .) so the uv workspace can resolve
# workspace path dependencies:
#   docker build -f apps/llm-service/Dockerfile .
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS uv_base
RUN cp "$(command -v uv)" /uv-bin && python3 -c "import os; os.utime('/uv-bin', (0, 0))"

FROM uv_base AS export
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY common/contracts/pyproject.toml ./common/contracts/pyproject.toml
COPY common/factors/pyproject.toml ./common/factors/pyproject.toml
COPY common/runtime/pyproject.toml ./common/runtime/pyproject.toml
COPY apps/llm-service/pyproject.toml ./apps/llm-service/pyproject.toml
COPY apps/data-engine/pyproject.toml ./apps/data-engine/pyproject.toml
RUN mkdir -p /out \
    && uv export --frozen --quiet --no-dev --no-header --no-annotate --no-emit-workspace \
        --no-emit-package infra2-sdk --package truealpha-llm-service \
        --output-file /out/requirements-thirdparty.txt \
    && uv export --frozen --quiet --no-dev --no-header --no-annotate --no-emit-workspace \
        --package truealpha-llm-service \
        --output-file /out/requirements-full.txt \
    && python3 -c 'import os, pathlib, re; pat = re.compile(r"^[^\s].*(?:\n[ \t]+.*)*", re.MULTILINE); tp = set(pat.findall(pathlib.Path("/out/requirements-thirdparty.txt").read_text(encoding="utf-8"))); sdk = [m for m in pat.findall(pathlib.Path("/out/requirements-full.txt").read_text(encoding="utf-8")) if m not in tp]; assert len(sdk) == 1 and sdk[0].startswith("infra2-sdk @ "), sdk; pathlib.Path("/out/requirements-sdk.txt").write_text(sdk[0] + "\n", encoding="utf-8"); os.utime("/out/requirements-thirdparty.txt", (0, 0)); os.utime("/out/requirements-sdk.txt", (0, 0))'

FROM uv_base AS wheels
WORKDIR /app
COPY common/contracts ./common/contracts
COPY common/runtime ./common/runtime
COPY apps/llm-service ./apps/llm-service
RUN --mount=type=cache,target=/root/.cache/uv \
    mkdir -p /wheels \
    && uv build --wheel --out-dir /wheels ./common/contracts \
    && uv build --wheel --out-dir /wheels ./common/runtime \
    && uv build --wheel --out-dir /wheels ./apps/llm-service \
    && python3 -c 'import glob, os; [os.utime(p, (0, 0)) for p in glob.glob("/wheels/*.whl")]'

FROM python:3.12-slim-bookworm AS runtime
WORKDIR /app
# psql: apply_migrations.sh below shells out to it; kept above Python layers so dependency bumps
# never re-run apt-get (#2100).
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*
# Three content-addressed Python layers (#2100): third-party wheels, infra2-sdk, workspace wheels.
RUN --mount=type=bind,from=uv_base,source=/uv-bin,target=/usr/local/bin/uv \
    --mount=type=bind,from=export,source=/out/requirements-thirdparty.txt,target=/tmp/requirements-thirdparty.txt \
    --mount=type=cache,target=/root/.cache/uv \
    UV_PYTHON_DOWNLOADS=never uv venv --python /usr/local/bin/python3 /app/.venv \
    && UV_PYTHON_DOWNLOADS=never uv pip install --python /app/.venv/bin/python \
        --compile-bytecode --link-mode copy --no-deps --require-hashes \
        -r /tmp/requirements-thirdparty.txt
RUN --mount=type=bind,from=uv_base,source=/uv-bin,target=/usr/local/bin/uv \
    --mount=type=bind,from=export,source=/out/requirements-sdk.txt,target=/tmp/requirements-sdk.txt \
    --mount=type=cache,target=/root/.cache/uv \
    UV_PYTHON_DOWNLOADS=never uv pip install --python /app/.venv/bin/python \
        --compile-bytecode --link-mode copy --no-deps --require-hashes \
        -r /tmp/requirements-sdk.txt
RUN --mount=type=bind,from=uv_base,source=/uv-bin,target=/usr/local/bin/uv \
    --mount=type=bind,from=wheels,source=/wheels,target=/wheels \
    UV_PYTHON_DOWNLOADS=never uv pip install --python /app/.venv/bin/python \
        --compile-bytecode --link-mode copy --no-deps /wheels/*.whl
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
# Schema DDL is app-owned (db/migrations/*.sql + db/roles.sql, idempotent) — bake it into this
# image so boot can apply it via $DATABASE_URL (#428).
COPY db/migrations ./db/migrations
COPY db/roles.sql ./db/roles.sql
COPY db/apply_migrations.sh ./db/apply_migrations.sh
# The environment manifest the service validates its process environment against at boot
# (#759, llm_service.main.ENV_MANIFEST_PATH).
COPY apps/llm-service/required-env.generated.json ./apps/llm-service/required-env.generated.json
ARG GIT_COMMIT_SHA=unknown
ENV GIT_COMMIT_SHA=${GIT_COMMIT_SHA}
USER 65532:65532
EXPOSE 8000
# NOTE: infra2's compose overrides this CMD with an inline entrypoint, so proxy-header and
# root-path handling lives in llm_service/main.py.
CMD ["sh", "-c", "sh ./db/apply_migrations.sh && exec python -m llm_service.main"]
