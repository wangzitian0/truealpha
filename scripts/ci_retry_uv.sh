#!/usr/bin/env bash
set -euo pipefail

# Retry `uv sync` when GitHub Releases CDN serves a truncated/XML payload that trips
# zip/header parsing on an otherwise valid uv.lock (#1982).

uv_bin="${UV_BIN:-uv}"
max_retries="${CI_RETRY_UV_MAX_RETRIES:-3}"
sleep_seconds="${CI_RETRY_UV_SLEEP_SECONDS:-5}"

log_file="$(mktemp)"
trap 'rm -f "$log_file"' EXIT

is_transient_uv_error() {
  grep -qiE \
    'Encountered an unexpected header|invalid zip|End-of-central-directory|zip.*corrupt|Not a valid zip|unexpected EOF|Unexpected HTTP response: (502|503|504)|504 Gateway|502 Bad Gateway|503 Service|<Error>' \
    "$1"
}

attempt=0
while true; do
  : > "$log_file"
  set +e
  "$uv_bin" sync "$@" 2>&1 | tee "$log_file"
  rc=${PIPESTATUS[0]}
  set -e

  if [ "$rc" -eq 0 ]; then
    exit 0
  fi

  if [ "$attempt" -lt "$max_retries" ] && is_transient_uv_error "$log_file"; then
    attempt=$((attempt + 1))
    echo "ci_retry_uv: transient uv sync failure (retry ${attempt}/${max_retries}); cleaning infra2-sdk cache and retrying in ${sleep_seconds}s" >&2
    "$uv_bin" cache clean infra2-sdk || true
    sleep "$sleep_seconds"
    continue
  fi

  exit "$rc"
done
