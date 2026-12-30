#!/bin/sh
# Does the migration chain of this tree keep the release before it running? (infra2-sdk#428)
#
# A release can break the one before it in three ways that one fresh-database pass of the
# chain never shows. Replay of the 25 newest commits that changed db/migrations (2026-11-26 to
# 2026-12-17) found two such commits, and the text scan that CI ran before this one gave both
# of them class A:
#
#   a165afab  moved tables to schema ops and left views behind: the chain of the release
#             before it fails on the new state
#   41b75669  dropped a column and views: the same, and its own chain failed on a second boot
#
# So this script walks the states a deploy walks. BASE is the commit before this one (the
# release that serves now); the tree of this commit is what boots next:
#
#   1. base boot      recreate the database and apply the chain of BASE
#   2. snapshot       catalog_snapshot --write-snapshot (what the BASE release needs)
#   3. new boot       apply the chain of this tree over the BASE state
#   4. compare        catalog_snapshot --against: what the BASE release lost
#   5. second boot    apply the chain of this tree again, over the state that step 3 made
#   6. rollback boot  apply the chain of BASE over the state that step 3 made
#
# Every step runs; the script names each one that failed and exits 1 if there is one.
#
#   DATABASE_URL   a database that this script may drop and create (reset_database.sh keeps
#                  its rule: loopback or a local socket). Required.
#   BASE_REF       the commit that holds the base db/ tree. Default HEAD^1: on a pull_request
#                  event the checkout is the merge commit and HEAD^1 is the tip of the base
#                  branch; on a push or merge_group event it is the commit before.
#   TRUEALPHA_PYTHON  the interpreter that has infra2_sdk with the postgres extra. Default
#                  .venv/bin/python.
set -eu

repo_root="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
base_ref="${BASE_REF:-HEAD^1}"
python="${TRUEALPHA_PYTHON:-$repo_root/.venv/bin/python}"

if [ -z "${DATABASE_URL:-}" ]; then
    echo "check_migration_compat.sh: DATABASE_URL is required (a database that this script drops and creates)" >&2
    exit 1
fi

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
if ! git -C "$repo_root" rev-parse --verify --quiet "$base_ref^{commit}" >/dev/null; then
    echo "check_migration_compat.sh: $base_ref is not a commit of this checkout (checkout with fetch-depth 2 or more)" >&2
    exit 1
fi
mkdir "$work/base"
git -C "$repo_root" archive "$base_ref" db | tar -x -C "$work/base"
base_db="$work/base/db"
new_db="$repo_root/db"
echo "check_migration_compat.sh: base $(git -C "$repo_root" rev-parse --short "$base_ref"), new $(git -C "$repo_root" rev-parse --short HEAD)"

failed=""
step() {
    name="$1"
    shift
    echo "== $name"
    if ! "$@"; then
        echo "check_migration_compat.sh: FAILED $name" >&2
        failed="$failed $name"
    fi
}

# Steps 1 and 2 describe the base release alone; if they fail there is nothing to compare.
sh "$base_db/reset_database.sh"
"$python" -m truealpha_tools.catalog_snapshot --write-snapshot "$work/base.snapshot.json"

step "new boot (the chain of this tree over the base state)" sh "$new_db/apply_migrations.sh"
step "compare (what the base release lost)" \
    "$python" -m truealpha_tools.catalog_snapshot --against "$work/base.snapshot.json" --json
step "second boot (the chain of this tree again)" sh "$new_db/apply_migrations.sh"
step "rollback boot (the chain of the base over the new state)" sh "$base_db/apply_migrations.sh"

if [ -n "$failed" ]; then
    echo "check_migration_compat.sh: the release before this one does not survive this chain; failed:$failed" >&2
    exit 1
fi
echo "check_migration_compat.sh: the base release survives the new chain (compare, second boot, rollback boot)"
