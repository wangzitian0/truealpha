"""Boot validation of `apps/data-engine/dagster-entrypoint.sh` (#1210 in infra2).

These tests run the real entrypoint with `sh` and the real `infra2_sdk` validator that
`uv.lock` pins. A fake `infra2_sdk` module hid an escape in infra2 (#1915 there): the
entrypoint imported a module that the image of the pinned release did not have.

The tests came from infra2 `common/tests/test_truealpha_data_engine.py`. infra2 deletes its
copy of this script, so the tests live next to the script here.

### Mutation evidence

- Remove the `python -m infra2_sdk.config assert ... --deployed` line from the script: 3 tests fail.
  These are `test_entrypoint_refuses_to_start_when_a_declared_variable_is_missing`,
  `test_entrypoint_requires_injected_variables_not_only_required_ones` and
  `test_entrypoint_reads_the_manifest_at_the_path_the_image_ships`. The script runs
  `exec` without a check.
- Change the manifest path in the script to `apps/data-engine/other-env.json`: 4 tests
  fail. These are the three above and
  `test_entrypoint_execs_the_command_when_every_declared_variable_is_present`. The
  validator does not find the manifest at the path that the image ships.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from data_engine.release_identity import ENV_MANIFEST_PATH

pytestmark = pytest.mark.contract

REPO_ROOT = Path(__file__).resolve().parents[3]
ENTRYPOINT = REPO_ROOT / "apps/data-engine/dagster-entrypoint.sh"

# The manifest path that the image reads. The Dockerfile copies the file to this path
# under WORKDIR /app (`test_release_identity.py` checks the COPY line).
EXPECTED_MANIFEST_PATH = ENV_MANIFEST_PATH.as_posix()

# Names that the fake secrets file defines. The values are fake.
SECRET_VALUES = {
    "DATABASE_URL": "postgresql://fake-user:fake-db-secret@127.0.0.1:5432/truealpha",
    "SEC_USER_AGENT": "fake-sec-user-agent-secret",
    "LLM_MODEL": "fake-llm-model-secret",
}

TARGET_SCRIPT = """\
#!/bin/sh
{
  printf 'ran\\n'
  printf 'arg=%s\\n' "$@"
  printf 'DAGSTER_POSTGRES_URL=%s\\n' "${DAGSTER_POSTGRES_URL-unset}"
} > "$TARGET_LOG"
"""


def _write_manifest(root, declared, manifest_path=EXPECTED_MANIFEST_PATH, *, optional_declared=()):
    """Write a manifest in the real SDK format."""
    from infra2_sdk.config import EnvironmentManifest

    optional_set = set(optional_declared)
    manifest = EnvironmentManifest.from_dict(
        {
            "source": "test",
            "fields": [
                {
                    "field": name.lower(),
                    "env": name,
                    "required": name not in optional_set,
                    "has_default": name in optional_set,
                    "sensitive": name == "DATABASE_URL",
                }
                for name in declared
            ],
        }
    )
    path = root / manifest_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest.to_dict()), encoding="utf-8")


def _run_entrypoint(tmp_path, *, declared, values=None, manifest_path=EXPECTED_MANIFEST_PATH, optional_declared=()):
    """Run dagster-entrypoint.sh with the real SDK validator and a recording exec target."""
    workdir = tmp_path / "app"
    workdir.mkdir()
    _write_manifest(workdir, declared, manifest_path, optional_declared=optional_declared)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # `python` on PATH is the interpreter that runs the tests, as the image's venv is.
    python_shim = bin_dir / "python"
    python_shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    python_shim.chmod(0o755)
    target = bin_dir / "target"
    target.write_text(TARGET_SCRIPT, encoding="utf-8")
    target.chmod(0o755)

    vault_file = tmp_path / "vault-rendered"
    vault_file.write_text(
        "".join(f"{name}={value}\n" for name, value in (SECRET_VALUES if values is None else values).items()),
        encoding="utf-8",
    )
    target_log = tmp_path / "target.log"
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "PYTHONDONTWRITEBYTECODE": "1",
        "SECRETS_ENV_FILE": str(vault_file),
        "TARGET_LOG": str(target_log),
    }
    result = subprocess.run(
        ["sh", str(ENTRYPOINT), str(target), "dagster-daemon", "run"],
        cwd=workdir,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return result, target_log


def test_entrypoint_refuses_to_start_when_a_declared_variable_is_missing(tmp_path):
    result, target_log = _run_entrypoint(tmp_path, declared=[*SECRET_VALUES, "SEC_API_KEY"])

    assert result.returncode != 0
    # The validator ran and named the missing variable. A failed import fails differently.
    assert "missing 1 variable(s)" in result.stderr, result.stderr
    assert "SEC_API_KEY" in result.stderr
    assert "ModuleNotFoundError" not in result.stderr
    assert not target_log.exists(), "exec ran after the validator failed"
    for value in SECRET_VALUES.values():
        assert value not in result.stdout + result.stderr


def test_entrypoint_execs_the_command_when_every_declared_variable_is_present(tmp_path):
    # DAGSTER_POSTGRES_URL is declared too: the validator sees it only if the entrypoint
    # exported it before the check ran, and the other values only if it sourced and
    # exported them.
    result, target_log = _run_entrypoint(tmp_path, declared=[*SECRET_VALUES, "DAGSTER_POSTGRES_URL"])

    assert result.returncode == 0, result.stderr
    ran = target_log.read_text(encoding="utf-8").splitlines()
    assert ran[0] == "ran"
    assert ran[1:3] == ["arg=dagster-daemon", "arg=run"]
    expected_url = SECRET_VALUES["DATABASE_URL"] + "?options=-csearch_path%3Ddagster"
    assert ran[3] == f"DAGSTER_POSTGRES_URL={expected_url}"


def test_entrypoint_refuses_blank_required_variable(tmp_path):
    """assert_env refuses when a variable declared required in the manifest is blank or missing."""
    values = {**SECRET_VALUES, "LLM_MODEL": ""}
    result, target_log = _run_entrypoint(tmp_path, declared=list(SECRET_VALUES), values=values)

    assert result.returncode != 0
    assert "LLM_MODEL" in result.stderr, result.stderr
    assert not target_log.exists()


def test_entrypoint_enforces_deployed_required_variable_even_when_manifest_marks_optional(tmp_path):
    """Deployed containers refuse missing required_in variables even when required=False and has_default=True."""
    from infra2_sdk.config import EnvironmentManifest, EnvironmentTier

    workdir = tmp_path / "app"
    workdir.mkdir()
    manifest = EnvironmentManifest.from_dict(
        {
            "source": "test",
            "fields": [
                {
                    "field": name.lower(),
                    "env": name,
                    "required": name != "SEC_USER_AGENT",
                    "required_in": (
                        [EnvironmentTier.PREVIEW.value, EnvironmentTier.STAGING.value, EnvironmentTier.PRODUCTION.value]
                        if name == "SEC_USER_AGENT"
                        else []
                    ),
                    "has_default": name == "SEC_USER_AGENT",
                    "sensitive": name == "DATABASE_URL",
                }
                for name in SECRET_VALUES
            ],
        }
    )
    mpath = workdir / EXPECTED_MANIFEST_PATH
    mpath.parent.mkdir(parents=True, exist_ok=True)
    mpath.write_text(json.dumps(manifest.to_dict()), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python_shim = bin_dir / "python"
    python_shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    python_shim.chmod(0o755)
    target = bin_dir / "target"
    target.write_text(TARGET_SCRIPT, encoding="utf-8")
    target.chmod(0o755)
    vault_file = tmp_path / "vault-rendered"
    vault_file.write_text(
        "".join(f"{k}={v}\n" for k, v in SECRET_VALUES.items() if k != "SEC_USER_AGENT"),
        encoding="utf-8",
    )
    target_log = tmp_path / "target.log"
    result = subprocess.run(
        ["sh", str(ENTRYPOINT), str(target), "dagster-daemon", "run"],
        cwd=workdir,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "PYTHONDONTWRITEBYTECODE": "1",
            "SECRETS_ENV_FILE": str(vault_file),
            "TARGET_LOG": str(target_log),
            "ENVIRONMENT": "staging",
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode != 0
    assert "SEC_USER_AGENT" in result.stderr, result.stderr
    assert not target_log.exists()


def test_entrypoint_reads_the_manifest_at_the_path_the_image_ships(tmp_path):
    result, target_log = _run_entrypoint(
        tmp_path,
        declared=list(SECRET_VALUES),
        manifest_path="elsewhere/required-env.generated.json",
    )

    assert result.returncode != 0
    assert "No such file" in result.stderr or "is missing" in result.stderr, result.stderr
    assert EXPECTED_MANIFEST_PATH in ENTRYPOINT.read_text(encoding="utf-8")
    assert not target_log.exists()


def test_entrypoint_keeps_the_vault_mount_as_default():
    # A deployment never sets SECRETS_ENV_FILE, so the default must stay the Vault mount.
    assert "${SECRETS_ENV_FILE:-/secrets/.env}" in ENTRYPOINT.read_text(encoding="utf-8")


def test_entrypoint_defers_boot_heartbeat_to_dagster_defs(tmp_path):
    """Boot heartbeat runs post-import in dagster_defs, so pre-exec shell must not touch ops heartbeats."""
    script_text = ENTRYPOINT.read_text(encoding="utf-8")
    assert "data_engine_boot_heartbeats" not in script_text

    values = {
        **SECRET_VALUES,
        "DATABASE_URL": "postgresql://fake-user:fake-db-secret@127.0.0.1:1/truealpha",
        "GIT_COMMIT_SHA": "abc1234",
        "IMAGE_DIGEST": "sha256:deadbeef",
    }
    result, target_log = _run_entrypoint(tmp_path, declared=list(SECRET_VALUES), values=values)

    assert result.returncode == 0, result.stderr
    assert target_log.exists(), "exec did not run"
    assert "warning: could not record data-engine boot heartbeat:" not in result.stderr
    assert "fake-db-secret" not in result.stdout + result.stderr


def test_record_boot_heartbeat_fails_soft_without_leaking_secrets(monkeypatch, capsys):
    from data_engine.dagster_defs import record_boot_heartbeat

    class _FailingPostgres:
        def __init__(self, **_kwargs):
            pass

        def connect(self, **_kwargs):
            raise RuntimeError("connect failed for postgresql://fake-user:fake-db-secret@127.0.0.1:1/truealpha")

    monkeypatch.setattr("infra2_sdk.storage.Postgres", _FailingPostgres)

    ok = record_boot_heartbeat(
        is_deployed=True,
        argv=["dagster", "api", "grpc"],
        environ={
            "DATABASE_URL": "postgresql://fake-user:fake-db-secret@127.0.0.1:1/truealpha",
            "GIT_COMMIT_SHA": "abc1234",
            "IMAGE_DIGEST": "sha256:deadbeef",
        },
    )

    assert ok is False
    captured = capsys.readouterr()
    assert "warning: could not record data-engine boot heartbeat: RuntimeError" in captured.err
    assert "fake-db-secret" not in captured.out + captured.err


@pytest.mark.parametrize(
    ("is_deployed", "argv", "environ"),
    [
        (
            False,
            ["dagster", "api", "grpc"],
            {"DATABASE_URL": "postgresql://u:p@127.0.0.1:1/db", "GIT_COMMIT_SHA": "abc1234"},
        ),
        (
            True,
            ["dagster", "api", "execute_run", "{}"],
            {"DATABASE_URL": "postgresql://u:p@127.0.0.1:1/db", "GIT_COMMIT_SHA": "abc1234"},
        ),
        (
            True,
            ["dagster", "api", "grpc"],
            {"DATABASE_URL": "postgresql://u:p@127.0.0.1:1/db", "GIT_COMMIT_SHA": "unknown"},
        ),
        (
            True,
            ["dagster", "api", "grpc"],
            {"DATABASE_URL": "", "GIT_COMMIT_SHA": "abc1234"},
        ),
    ],
)
def test_record_boot_heartbeat_skips_when_guards_fail(
    monkeypatch, is_deployed: bool, argv: list[str], environ: dict[str, str]
):
    from data_engine import dagster_defs

    called: list[str] = []

    class _SentinelPostgres:
        def __init__(self, **_kwargs):
            called.append("init")

    monkeypatch.setattr("infra2_sdk.storage.Postgres", _SentinelPostgres)

    assert dagster_defs.record_boot_heartbeat(is_deployed=is_deployed, argv=argv, environ=environ) is False
    assert called == []


def test_record_boot_heartbeat_persists_when_all_guards_pass(monkeypatch):
    from data_engine import dagster_defs

    recorded: list[tuple[str, tuple[str, str]]] = []

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def execute(self, sql: str, params: tuple[str, str]) -> None:
            recorded.append((sql, params))

    class _FakePostgres:
        def __init__(self, *, url: str, connect_timeout: float):
            assert url == "postgresql://u:p@db.internal:5432/truealpha"
            assert connect_timeout == 3.0

        def connect(self, *, autocommit: bool):
            assert autocommit is True
            return _FakeConn()

    monkeypatch.setattr("infra2_sdk.storage.Postgres", _FakePostgres)

    ok = dagster_defs.record_boot_heartbeat(
        is_deployed=True,
        argv=["dagster", "api", "grpc"],
        environ={
            "DATABASE_URL": "postgresql://u:p@db.internal:5432/truealpha",
            "GIT_COMMIT_SHA": "abc1234",
            "IMAGE_DIGEST": "sha256:deadbeef",
        },
    )

    assert ok is True
    assert recorded == [
        (
            "insert into ops.data_engine_boot_heartbeats (git_sha, image_digest) values (%s, %s)",
            ("abc1234", "sha256:deadbeef"),
        )
    ]


def test_entrypoint_appends_dagster_search_path_with_ampersand_when_dsn_has_query_params(tmp_path):
    dsn_with_query = f"{SECRET_VALUES['DATABASE_URL']}?sslmode=require"
    values = {**SECRET_VALUES, "DATABASE_URL": dsn_with_query}
    result, target_log = _run_entrypoint(tmp_path, declared=[*SECRET_VALUES, "DAGSTER_POSTGRES_URL"], values=values)

    assert result.returncode == 0, result.stderr
    ran = target_log.read_text(encoding="utf-8").splitlines()
    assert ran[3] == f"DAGSTER_POSTGRES_URL={dsn_with_query}&options=-csearch_path%3Ddagster"
