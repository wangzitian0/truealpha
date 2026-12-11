"""Focused unit tests for ``truealpha_tools.code_checks``."""

from __future__ import annotations

import subprocess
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
