"""Focused unit tests for ``truealpha_tools.code_checks``."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from truealpha_tools import code_checks

pytestmark = pytest.mark.gate


def test_run_diff_lint_checks_workflow_yaml_and_shell_scripts(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    workflow = tmp_path / ".github" / "workflows" / "ok.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: ok\n", encoding="utf-8")
    script = tmp_path / "ok.sh"
    script.write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")

    assert code_checks.run_diff_lint(tmp_path, base="HEAD") == 0

    workflow.write_text("bad: [unterminated\n", encoding="utf-8")
    assert code_checks.run_diff_lint(tmp_path, base="HEAD") == 1


def test_run_diff_lint_fails_when_base_ref_is_missing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    assert code_checks.run_diff_lint(tmp_path, base="missing-ref") == 2
    assert "no such ref missing-ref" in capsys.readouterr().err


def test_run_env_manifests_and_contract_conformance_pass_on_repo() -> None:
    repo = Path(__file__).resolve().parents[3]
    assert code_checks.run_env_manifests(repo) == 0
    assert code_checks.run_contract_conformance(repo) == 0
    assert code_checks.run_no_trade_api(repo) == 0


def test_check_web_env_manifest_rejects_undeclared_process_env(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = tmp_path / "apps" / "app-web" / "required-env.manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"fields": [{"env": "DECLARED_VAR"}]}', encoding="utf-8")
    src = tmp_path / "apps" / "app-web" / "src" / "sample.ts"
    src.parent.mkdir(parents=True)
    src.write_text("export const x = process.env.DECLARED_VAR;\n", encoding="utf-8")
    assert code_checks._check_web_process_env(tmp_path) is True

    src.write_text("export const y = process.env.UNDECLARED_VAR;\n", encoding="utf-8")
    assert code_checks._check_web_process_env(tmp_path) is False
    assert "UNDECLARED_VAR" in capsys.readouterr().err


def _init_repo_with_web(tmp_path: Path) -> Path:
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    web_file = tmp_path / "apps" / "app-web" / "src" / "index.ts"
    web_file.parent.mkdir(parents=True)
    web_file.write_text("export const ok = 1;\n", encoding="utf-8")
    (tmp_path / "apps" / "app-web" / "node_modules").mkdir(parents=True)
    (tmp_path / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md", "apps/app-web/src/index.ts"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)
    return web_file


def test_run_web_typecheck_skips_when_only_non_web_files_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _init_repo_with_web(tmp_path)
    (tmp_path / "README.md").write_text("python-only change\n", encoding="utf-8")
    monkeypatch.setattr(code_checks.shutil, "which", lambda _name: (_ for _ in ()).throw(AssertionError("bun called")))

    assert code_checks.run_web_typecheck(tmp_path, base="HEAD") == 0
    assert "skipped" in capsys.readouterr().out


def test_run_web_typecheck_runs_on_deleted_or_moved_web_file_and_all_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    web_file = _init_repo_with_web(tmp_path)
    monkeypatch.setattr(code_checks.shutil, "which", lambda _name: "/usr/bin/bun")
    calls: list[tuple[list[str], Path]] = []

    def _fake_run(label: str, argv: list[str], *, cwd: Path) -> bool:
        del label
        calls.append((list(argv), cwd))
        return True

    monkeypatch.setattr(code_checks, "_run", _fake_run)

    # Deleted file under apps/app-web/ must trigger typecheck.
    web_file.unlink()
    assert code_checks.run_web_typecheck(tmp_path, base="HEAD") == 0
    assert len(calls) == 1

    # Moved-out file under apps/app-web/ must still trigger typecheck (--no-renames).
    subprocess.run(["git", "checkout", "--", "apps/app-web/src/index.ts"], cwd=tmp_path, check=True)
    subprocess.run(["git", "mv", "apps/app-web/src/index.ts", "README_MOVED.ts"], cwd=tmp_path, check=True)
    assert code_checks.run_web_typecheck(tmp_path, base="HEAD") == 0
    assert len(calls) == 2

    # Missing base ref or --all must fall back to full check instead of skipping.
    subprocess.run(["git", "reset", "--hard", "HEAD"], cwd=tmp_path, check=True, capture_output=True)
    assert code_checks.run_web_typecheck(tmp_path, base="missing-ref") == 0
    assert code_checks.run_web_typecheck(tmp_path, base="HEAD", all_files=True) == 0
    assert len(calls) == 4


def test_check_schema_cli_passes_repo_migrations_and_blocks_class_c(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[3]
    res = subprocess.run(
        [
            sys.executable,
            "-m",
            "infra2_sdk.delivery",
            "check-schema",
            "--database-url",
            "",
            "--sql-migrations-dir",
            str(repo / "db" / "migrations"),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert json.loads(res.stdout)["rollback_class"] == "A"

    unsafe_dir = tmp_path / "migrations"
    unsafe_dir.mkdir()
    (unsafe_dir / "0001_unsafe.sql").write_text(
        "DROP TABLE IF EXISTS staging.legacy_tmp;\nALTER TABLE staging.entities ADD COLUMN req text NOT NULL;\n",
        encoding="utf-8",
    )
    bad = subprocess.run(
        [
            sys.executable,
            "-m",
            "infra2_sdk.delivery",
            "check-schema",
            "--database-url",
            "",
            "--sql-migrations-dir",
            str(unsafe_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode != 0
    assert json.loads(bad.stdout)["rollback_class"] == "C"


def test_code_checks_batch_runs_all_checks_and_stops_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[str] = []
    monkeypatch.setattr(code_checks, "run_no_trade_api", lambda _repo: ran.append("no-trade-api") or 0)
    monkeypatch.setattr(code_checks, "run_env_manifests", lambda _repo: ran.append("env-manifests") or 0)
    monkeypatch.setattr(code_checks, "run_contract_conformance", lambda _repo: ran.append("contract-conformance") or 1)
    monkeypatch.setattr(code_checks, "run_diff_lint", lambda _repo, base="origin/main": ran.append("diff-lint") or 0)

    assert code_checks.main(["batch", "no-trade-api", "env-manifests"]) == 0
    assert ran == ["no-trade-api", "env-manifests"]

    ran.clear()
    assert code_checks.main(["batch", "no-trade-api", "contract-conformance", "diff-lint"]) == 1
    assert ran == ["no-trade-api", "contract-conformance"]
