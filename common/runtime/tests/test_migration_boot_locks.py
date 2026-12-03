"""A boot never waits on a lock (2026-09-17 production incident).

`db/apply_migrations.sh` replays every migration on every llm-service boot. The v0.0.81
production boot spent 108 s of its 132 s inside `0017_contract_objects.sql` (folded into the baseline since): a
`standard_backfill_pipeline` run held ROW EXCLUSIVE on `staging.contract_objects` in a
long transaction, and 0017 re-ran `alter column ... set default` (ACCESS EXCLUSIVE),
`create index if not exists` (SHARE, taken before the name is looked up) and
`drop trigger` + `create trigger` (SHARE ROW EXCLUSIVE) whether or not anything had to
change. The healthcheck gave up, deploy_v2's in-service check failed the rollout, and
the API was down until the backfill committed.

The 2026-10-15 staging boot is the row-level form of the same incident (#1412). A forced
`topt_live_pipeline` tick ran in one transaction for about 14 minutes. Its first statement
wrote the `mart.environment_identity` row, and the tick held that row write until its first
commit. The boot replayed `insert ... on conflict (singleton) do nothing` against that row.
Postgres makes such an insert wait for an open transaction that wrote the conflicting row.
The replay hit lock_timeout and the container restarted 7 times. A table lock did not cause
it, so the table-level tests below could not see it.

Three properties are asserted here, against a real Postgres:

* a replay of the whole chain completes while other sessions hold the locks ordinary
  work holds — ROW EXCLUSIVE on every table (an open transaction that inserted a row, for
  the incident's table) and ACCESS SHARE on every view (a reader) — because every
  migration only takes a lock when the catalog says there is something to change,
* a replay of the whole chain completes while an open transaction has written every row
  that the database holds, because a replayed seed statement does not touch a row that
  already holds its seeded value, and
* the runner bounds every wait: a lock timeout is retried from the file's first
  statement a bounded number of times and then fails loudly, naming the file and the
  transactions that held the locks; a statement timeout or a SQL error is not retried.
"""

from __future__ import annotations

import os
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from truealpha_runtime.testing import isolated_test_database

pytestmark = pytest.mark.gate

REPO_ROOT = Path(__file__).resolve().parents[3]
DB_DIR = REPO_ROOT / "db"
RUNNER = DB_DIR / "apply_migrations.sh"
REPLAY_SEED = DB_DIR / "tests" / "contract_kind_replay_seed.sql"

#: Application schemas the migrations own; a lock anywhere in them can stall a boot.
APPLICATION_SCHEMAS = ("raw", "staging", "mart", "app", "ops", "dagster")

#: The replay under contention runs with this lock_timeout and no retry, so a single
#: statement that still needs a conflicting lock fails the test at once and names itself.
STRICT = {"TRUEALPHA_MIGRATION_LOCK_TIMEOUT": "1s", "TRUEALPHA_MIGRATION_LOCK_ATTEMPTS": "1"}


@pytest.fixture
def empty_database() -> Iterator[str]:
    """A database of its own, so holding locks and replaying the chain touch nothing shared."""
    with isolated_test_database("bootlocks", apply_chain=False) as db:
        yield str(db)


def run_runner(
    database_url: str, db_dir: Path = DB_DIR, **knobs: str
) -> tuple[subprocess.CompletedProcess[str], float]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PG", "TRUEALPHA_MIGRATION_", "MIGRATION_"))
    }
    environment.pop("MIGRATIONS_DATABASE_URL", None)
    environment |= {"DATABASE_URL": database_url, "TRUEALPHA_DB_DIR": str(db_dir), **knobs}
    started = time.monotonic()
    completed = subprocess.run(
        ["sh", str(RUNNER)], env=environment, capture_output=True, text=True, check=False, timeout=300
    )
    return completed, time.monotonic() - started


def _output(completed: subprocess.CompletedProcess[str]) -> str:
    return completed.stdout + completed.stderr


@pytest.fixture(scope="module")
def migrated_database() -> Iterator[str]:
    """The chain applied, rows seeded, and the chain applied again — the state every
    deployed database is in when the next boot replays it."""
    with isolated_test_database("bootlocks_migrated", apply_chain=False) as db_url:
        completed, _ = run_runner(db_url)
        assert completed.returncode == 0, _output(completed)[-4000:]
        seeded = subprocess.run(
            ["psql", "--no-password", db_url, "-X", "-q", "-v", "ON_ERROR_STOP=1", "-f", str(REPLAY_SEED)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert seeded.returncode == 0, seeded.stdout + seeded.stderr
        completed, _ = run_runner(db_url)
        assert completed.returncode == 0, _output(completed)[-4000:]
        yield str(db_url)


def _insert_contract_object(connection: psycopg.Connection) -> None:
    digest = uuid.uuid4().hex * 2  # 64 hex characters
    connection.execute(
        "insert into staging.contract_objects (contract_id, contract_kind, content_sha256, payload) "
        "values (%s, 'registry_snapshot', %s, '{}'::jsonb)",
        (f"registry-snapshot:{digest}", digest),
    )


def test_a_replay_does_not_wait_for_a_backfill_writing_contract_objects(migrated_database: str) -> None:
    """The incident, exactly: an open transaction that inserted into staging.contract_objects."""
    with psycopg.connect(migrated_database) as backfill:
        _insert_contract_object(backfill)  # transaction left open: ROW EXCLUSIVE is held
        completed, elapsed = run_runner(migrated_database, **STRICT)
        backfill.rollback()
    assert completed.returncode == 0, _output(completed)[-4000:]
    assert "LOCK TIMEOUT" not in _output(completed)
    # A clean replay is ~15 s on production and ~3 s here; the incident took 108 s in 0017.
    assert elapsed < 60, f"replay took {elapsed:.1f}s"


def test_a_replay_does_not_wait_for_any_writer_or_reader(migrated_database: str) -> None:
    """Every table written and every view read by an open transaction: the replay is a read."""
    with psycopg.connect(migrated_database) as holder:
        relations = holder.execute(
            """
            select format('%%I.%%I', n.nspname, c.relname), c.relkind
              from pg_class as c
              join pg_namespace as n on n.oid = c.relnamespace
             where n.nspname = any(%s) and c.relkind in ('r', 'p', 'v', 'm')
             order by 1
            """,
            (list(APPLICATION_SCHEMAS),),
        ).fetchall()
        tables = [name for name, kind in relations if kind in ("r", "p")]
        views = [name for name, kind in relations if kind in ("v", "m")]
        assert len(tables) > 50 and len(views) > 10, (len(tables), len(views))
        _insert_contract_object(holder)
        holder.execute(sql.SQL("lock table {} in row exclusive mode").format(sql.SQL(", ").join(map(sql.SQL, tables))))
        for view in views:
            holder.execute(sql.SQL("select 1 from {} limit 0").format(sql.SQL(view)))
        completed, elapsed = run_runner(migrated_database, **STRICT)
        holder.rollback()
    assert completed.returncode == 0, _output(completed)[-4000:]
    assert "LOCK TIMEOUT" not in _output(completed)
    assert elapsed < 60, f"replay took {elapsed:.1f}s"


# --- row writes: an open transaction that wrote a row the chain seeds ---------------------

#: The tables that the chain itself fills on an empty database. Measured 2026-10-20: a fresh
#: chain leaves rows in exactly these seven. The holder below finds its tables in the catalog.
#: This set only proves that the catalog walk reached the seeds, so the test cannot pass while
#: it holds nothing.
CHAIN_SEED_TABLES = frozenset(
    {
        "mart.environment_identity",
        "mart.freshness_limit",
        "mart.served_artifact",
        "staging.entity_alias_schemes",
        "staging.entity_kinds",
        "staging.entity_relation_types",
        "staging.issuer_cik_predecessors",
    }
)

#: The statement that `ensure_environment_identity` ran at the start of every capture tick
#: before #1412 (apps/data-engine/src/data_engine/datahub/production_topt/composition.py).
#: The tick then held the row write until its first commit, about 14 minutes later. A tick
#: that changes the declared environment still writes the row in this way.
TICK_DECLARATION = """
insert into mart.environment_identity (singleton, environment, declared_at)
values (true, %s, clock_timestamp())
on conflict (singleton) do update set
    environment = excluded.environment,
    declared_at = excluded.declared_at
"""


def _write_every_row_again(holder: psycopg.Connection) -> dict[str, int]:
    """Write every row of every application table again, in the holder's open transaction.

    `update <table> set <column> = <column>` changes no value. Each row still gets a new
    version that the open transaction owns, and that is the lock an uncommitted write leaves
    on a row. `select ... for update` is not sufficient: Postgres does not make an
    `on conflict do nothing` insert wait for a row that is only locked. The append-only
    triggers refuse an update, so the session sets `session_replication_role = replica`.
    That setting needs a superuser, which CI and the local podman recipe connect as.
    Returns the number of rows written, per table that holds rows.
    """
    tables = holder.execute(
        """
        select format('%%I.%%I', n.nspname, c.relname),
               (select quote_ident(a.attname)
                  from pg_attribute as a
                 where a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped
                   and a.attgenerated = '' and a.attidentity = ''
                 order by a.attnum
                 limit 1)
          from pg_class as c
          join pg_namespace as n on n.oid = c.relnamespace
         where n.nspname = any(%s) and c.relkind in ('r', 'p') and not c.relispartition
         order by 1
        """,
        (list(APPLICATION_SCHEMAS),),
    ).fetchall()
    holder.execute("set local session_replication_role = replica")
    written: dict[str, int] = {}
    for table, column in tables:
        assert column is not None, f"{table} has no column that an update can name"
        rows = holder.execute(
            sql.SQL("update {table} set {column} = {column}").format(table=sql.SQL(table), column=sql.SQL(column))
        ).rowcount
        if rows > 0:
            written[table] = rows
    return written


def test_a_replay_does_not_wait_for_an_open_transaction_that_wrote_every_row(migrated_database: str) -> None:
    """Every row that the database holds, written again by one open transaction.

    The generic form of the 2026-10-15 staging boot: a seed statement that a later migration
    adds is held here as soon as it puts a row in the database.
    """
    with psycopg.connect(migrated_database) as holder:
        written = _write_every_row_again(holder)
        assert CHAIN_SEED_TABLES <= written.keys(), sorted(CHAIN_SEED_TABLES - written.keys())
        completed, elapsed = run_runner(migrated_database, **STRICT)
        holder.rollback()
    assert completed.returncode == 0, _output(completed)[-4000:]
    assert "LOCK TIMEOUT" not in _output(completed)
    assert elapsed < 60, f"replay took {elapsed:.1f}s"


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_a_replay_does_not_wait_for_a_tick_that_declared_its_environment(
    migrated_database: str, environment: str
) -> None:
    """The 2026-10-15 staging boot, exactly: the tick's declaration is written and not committed.

    "production" is the value that the chain seeds. The write still makes a new row version,
    so a replay that touches the row waits for it whether or not the value changed.
    """
    with psycopg.connect(migrated_database) as tick:
        tick.execute(TICK_DECLARATION, (environment,))
        completed, elapsed = run_runner(migrated_database, **STRICT)
        tick.rollback()
    assert completed.returncode == 0, _output(completed)[-4000:]
    assert "LOCK TIMEOUT" not in _output(completed)
    assert elapsed < 60, f"replay took {elapsed:.1f}s"


# --- the runner's own bounds, over a two-file chain ---------------------------------------


def _chain(tmp_path: Path, *migrations: tuple[str, str]) -> Path:
    (tmp_path / "migrations").mkdir()
    for name, body in migrations:
        (tmp_path / "migrations" / name).write_text(body)
    (tmp_path / "roles.sql").write_text("select 1;\n")
    return tmp_path


def _table(database_url: str) -> None:
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute("create table public.boot_lock_probe (id int)")


NEEDS_A_STRONG_LOCK = "alter table public.boot_lock_probe add column if not exists note text;\n"


def test_a_lock_timeout_is_retried_with_backoff_and_then_fails_loudly(empty_database: str, tmp_path: Path) -> None:
    _table(empty_database)
    db_dir = _chain(
        tmp_path,
        ("0001_first.sql", "select 1;\n"),
        ("0002_needs_lock.sql", NEEDS_A_STRONG_LOCK),
        ("0003_never_reached.sql", "create table public.never_reached (id int);\n"),
    )
    with psycopg.connect(empty_database) as holder:
        holder.execute("insert into public.boot_lock_probe values (1)")
        completed, elapsed = run_runner(
            empty_database,
            db_dir,
            TRUEALPHA_MIGRATION_LOCK_TIMEOUT="100ms",
            TRUEALPHA_MIGRATION_LOCK_ATTEMPTS="3",
            TRUEALPHA_MIGRATION_LOCK_BACKOFF_SECONDS="0",
        )
        holder.rollback()
    output = _output(completed)
    assert completed.returncode != 0
    assert elapsed < 10, f"{elapsed:.1f}s"
    assert output.count("LOCK TIMEOUT") == 3, output
    assert "0002_needs_lock.sql at line 1, attempt 3/3" in output
    # ... and it says which transaction held which lock.
    assert "public.boot_lock_probe(RowExclusive)" in output, output
    assert "FAILED" in output and "0002_needs_lock.sql" in output
    assert "0003_never_reached.sql" not in output
    with psycopg.connect(empty_database) as check:
        assert check.execute("select to_regclass('public.never_reached')").fetchone() == (None,)


def test_a_lock_released_between_attempts_lets_the_boot_finish(empty_database: str, tmp_path: Path) -> None:
    _table(empty_database)
    db_dir = _chain(tmp_path, ("0001_needs_lock.sql", NEEDS_A_STRONG_LOCK))
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PG", "TRUEALPHA_MIGRATION_")) and key != "MIGRATIONS_DATABASE_URL"
    } | {
        "DATABASE_URL": empty_database,
        "TRUEALPHA_DB_DIR": str(db_dir),
        "TRUEALPHA_MIGRATION_LOCK_TIMEOUT": "200ms",
        "TRUEALPHA_MIGRATION_LOCK_ATTEMPTS": "5",
        "TRUEALPHA_MIGRATION_LOCK_BACKOFF_SECONDS": "1",
    }
    with psycopg.connect(empty_database) as holder:
        holder.execute("insert into public.boot_lock_probe values (1)")
        runner = subprocess.Popen(
            ["sh", str(RUNNER)], env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        try:
            time.sleep(0.4)  # the first attempt has timed out by now; commit before the retry
            holder.rollback()
            output, _ = runner.communicate(timeout=60)
        finally:
            if runner.poll() is None:
                runner.kill()
    assert runner.returncode == 0, output
    assert "LOCK TIMEOUT" in output and "retrying" in output
    with psycopg.connect(empty_database) as check:
        columns = check.execute(
            "select attname from pg_attribute where attrelid = 'public.boot_lock_probe'::regclass and attnum > 0"
        ).fetchall()
    assert ("note",) in columns


def test_the_lock_budget_caps_the_total_wait(empty_database: str, tmp_path: Path) -> None:
    _table(empty_database)
    db_dir = _chain(tmp_path, ("0001_needs_lock.sql", NEEDS_A_STRONG_LOCK))
    with psycopg.connect(empty_database) as holder:
        holder.execute("insert into public.boot_lock_probe values (1)")
        completed, elapsed = run_runner(
            empty_database,
            db_dir,
            TRUEALPHA_MIGRATION_LOCK_TIMEOUT="100ms",
            TRUEALPHA_MIGRATION_LOCK_ATTEMPTS="50",
            TRUEALPHA_MIGRATION_LOCK_BACKOFF_SECONDS="1",
            TRUEALPHA_MIGRATION_LOCK_BUDGET_SECONDS="2",
        )
        holder.rollback()
    assert completed.returncode != 0
    assert elapsed < 10, f"{elapsed:.1f}s"
    assert "attempt 50/50" not in _output(completed)
    assert "FAILED" in _output(completed)


def test_a_statement_timeout_is_not_retried(empty_database: str, tmp_path: Path) -> None:
    db_dir = _chain(tmp_path, ("0001_slow.sql", "select pg_sleep(2);\n"))
    completed, elapsed = run_runner(
        empty_database, db_dir, TRUEALPHA_MIGRATION_STATEMENT_TIMEOUT="200ms", TRUEALPHA_MIGRATION_LOCK_ATTEMPTS="3"
    )
    output = _output(completed)
    assert completed.returncode != 0
    assert "57014" in output and "not a lock timeout; no retry" in output
    assert "LOCK TIMEOUT" not in output
    assert elapsed < 2, f"{elapsed:.1f}s"


def test_a_sql_error_fails_the_boot_without_a_retry(empty_database: str, tmp_path: Path) -> None:
    db_dir = _chain(
        tmp_path,
        ("0001_broken.sql", "select * from public.does_not_exist;\n"),
        ("0002_after.sql", "create table public.after_broken (id int);\n"),
    )
    completed, _ = run_runner(empty_database, db_dir)
    output = _output(completed)
    assert completed.returncode != 0
    assert "not a lock timeout; no retry" in output
    assert "0002_after.sql" not in output


def test_the_session_carries_both_timeouts(empty_database: str, tmp_path: Path) -> None:
    db_dir = _chain(
        tmp_path,
        (
            "0001_show.sql",
            "select 'lock_timeout=' || current_setting('lock_timeout'), "
            "'statement_timeout=' || current_setting('statement_timeout');\n",
        ),
    )
    completed, _ = run_runner(empty_database, db_dir)
    assert completed.returncode == 0, _output(completed)
    assert "lock_timeout=5s" in completed.stdout and "statement_timeout=1min" in completed.stdout, completed.stdout


def test_non_numeric_knobs_are_refused(empty_database: str, tmp_path: Path) -> None:
    db_dir = _chain(tmp_path, ("0001_noop.sql", "select 1;\n"))
    completed, _ = run_runner(empty_database, db_dir, TRUEALPHA_MIGRATION_LOCK_ATTEMPTS="three")
    assert completed.returncode != 0
    assert "whole numbers" in completed.stderr
    completed, _ = run_runner(empty_database, db_dir, TRUEALPHA_MIGRATION_LOCK_ATTEMPTS="0")
    assert completed.returncode != 0
    assert "at least 1" in completed.stderr


def test_cf8_append_only_triggers_block_update_delete_and_deepening_schedule_seeded(migrated_database: str) -> None:
    """CF-8: staging.sec_filing_covers & ops.data_engine_boot_heartbeats refuse UPDATE/DELETE,
    deepen_uncertain_cells_schedule is seeded in mart.served_artifact, and double replay succeeds lock-free."""
    with psycopg.connect(migrated_database) as conn:
        seeded = conn.execute(
            "select artifact_key, lane, family from mart.served_artifact where schedule_name = %s",
            ("deepen_uncertain_cells_schedule",),
        ).fetchone()
        assert seeded == ("deepen-uncertain-cells", "deepening", "daily")

        with conn.transaction():
            conn.execute(
                "insert into staging.sec_filing_covers "
                "(cik, accession, parser_version, form, filing_date, primary_document, "
                "securities_json, titles_json, registrants_json) "
                "values (320193, '0000320193-26-999999', 'test-v1', '10-K', '2026-01-01', "
                "'a.htm', '{}'::jsonb, '{}'::jsonb, '{}'::jsonb) "
                "on conflict do nothing"
            )
            with pytest.raises(psycopg.errors.RaiseException), conn.transaction():
                conn.execute(
                    "update staging.sec_filing_covers set primary_document = 'tampered.htm' "
                    "where cik = 320193 and accession = '0000320193-26-999999' and parser_version = 'test-v1'"
                )
            with pytest.raises(psycopg.errors.RaiseException), conn.transaction():
                conn.execute(
                    "delete from staging.sec_filing_covers "
                    "where cik = 320193 and accession = '0000320193-26-999999' and parser_version = 'test-v1'"
                )

            conn.execute(
                "insert into ops.data_engine_boot_heartbeats (git_sha, image_digest) values ('abc1234', 'sha256:0000')"
            )
            with pytest.raises(psycopg.errors.RaiseException), conn.transaction():
                conn.execute(
                    "update ops.data_engine_boot_heartbeats set git_sha = 'tampered' where git_sha = 'abc1234'"
                )
            with pytest.raises(psycopg.errors.RaiseException), conn.transaction():
                conn.execute("delete from ops.data_engine_boot_heartbeats where git_sha = 'abc1234'")
            raise psycopg.Rollback

    for _ in range(2):
        completed, elapsed = run_runner(migrated_database, **STRICT)
        assert completed.returncode == 0, _output(completed)[-4000:]
        assert "LOCK TIMEOUT" not in _output(completed)
        assert elapsed < 60, f"replay took {elapsed:.1f}s"
