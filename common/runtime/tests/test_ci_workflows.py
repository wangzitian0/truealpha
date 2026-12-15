"""Focused CI workflow and runtime-hooks manifest invariants (#1647, #1692)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.gate

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"


def _chained_checks(hooks: object) -> list[str]:
    """Names of checks whose shell command chains two commands with `&&`."""
    return [row.id for row in getattr(hooks, "checks") if any("&&" in part for part in row.argv)]


EXPECTED_CELL_CHECKS = {
    "local.pre": ["diff_lint", "no_trade_api", "env_manifests", "contract_conformance", "web_typecheck"],
    "ci.pre": ["no_trade_api", "env_manifests", "contract_conformance", "ruff_lint", "mypy"],
    "preview.operation": ["smoke"],
    "preview.post": ["health", "walk_tree"],
    "staging.operation": ["smoke"],
    "staging.post": ["health", "walk_tree", "surface", "prod_surface"],
    "prod.operation": ["smoke"],
    "prod.post": ["health", "surface", "prod_surface"],
    "scheduled_audit": ["health", "nightly_verdicts"],
}


def _load_hooks():  # type: ignore[no-untyped-def]
    from infra2_sdk.delivery import RuntimeHooksManifest

    return RuntimeHooksManifest.from_file(REPO_ROOT / "runtime-hooks.manifest.json")


def test_runtime_hooks_manifest_is_schema_3_and_maps_each_check_to_its_cells() -> None:
    from infra2_sdk.delivery import CELL_POLICIES

    hooks = _load_hooks()
    assert hooks.schema_version == 3
    assert len(CELL_POLICIES) == 12
    assert "local.post" not in CELL_POLICIES and "ci.post" not in CELL_POLICIES
    assert _chained_checks(hooks) == []
    resolved = {cell: [c.id for c in hooks.checks if cell in c.resolve_cells()] for cell in CELL_POLICIES}
    assert {cell: ids for cell, ids in resolved.items() if ids} == EXPECTED_CELL_CHECKS


def test_runtime_hooks_check_hooks_reports_cells_and_policy_for_manifest(tmp_path: Path) -> None:
    from infra2_sdk.delivery import CELL_POLICIES

    manifest = {
        "schema_version": 3,
        "service": "truealpha/app",
        "checks": [
            {
                "id": "health",
                "needs": ["running_service"],
                "argv": [sys.executable, "-c", "import sys; sys.exit(0)"],
                "timeout_seconds": 30,
            },
            {
                "id": "walk_tree",
                "needs": ["running_service"],
                "argv": [sys.executable, "-c", "import sys; sys.exit(0)"],
                "timeout_seconds": 30,
            },
        ],
    }
    manifest_path = tmp_path / "runtime-hooks.manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "infra2_sdk.delivery",
            "check-hooks",
            str(manifest_path),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    payload = json.loads(proc.stdout)
    assert payload["service"] == "truealpha/app"
    assert CELL_POLICIES["staging.post"].stop_on_fail is False
    expected_cells = ["preview.post", "staging.post", "prod.post", "scheduled_audit"]
    assert payload["checks"] == {
        "health": expected_cells,
        "walk_tree": expected_cells,
    }


def test_runtime_hooks_manifest_refuses_schema_2_and_shell_chains() -> None:
    from infra2_sdk.delivery import RuntimeHooksManifest

    raw = json.loads((REPO_ROOT / "runtime-hooks.manifest.json").read_text(encoding="utf-8"))
    schema_2 = {**raw, "schema_version": 2}
    with pytest.raises(ValueError, match="schema_version"):
        RuntimeHooksManifest.model_validate(schema_2)

    with_chain = json.loads(json.dumps(raw))
    with_chain["checks"][0]["argv"] = ["sh", "-c", "first && second"]
    assert _chained_checks(RuntimeHooksManifest.model_validate(with_chain)) == [with_chain["checks"][0]["id"]]

    with_empty_checks = {**raw, "inherit": None, "checks": []}
    with pytest.raises(ValueError, match="at least one check"):
        RuntimeHooksManifest.model_validate(with_empty_checks)


def test_browser_check_uses_headless_shell_and_each_cell_fits_its_budget() -> None:
    from infra2_sdk.delivery import CELL_POLICIES

    hooks = _load_hooks()
    walk_tree = next(row for row in hooks.checks if row.id == "walk_tree")
    assert "--only-shell" in walk_tree.bootstrap
    for cell in EXPECTED_CELL_CHECKS:
        total = sum(row.timeout_seconds for row in hooks.checks if cell in row.resolve_cells())
        assert total <= CELL_POLICIES[cell].budget_seconds, (cell, total)


def test_prod_surface_manifest_timeout_outlasts_its_retry_window() -> None:
    """The hook runner stops a check at its manifest timeout; prod_surface must end by itself first (#1973, #1977)."""
    import shlex

    from truealpha_tools import prod_surface

    check = next(row for row in _load_hooks().checks if row.id == "prod_surface")
    tokens = shlex.split(check.argv[-1])
    retry_timeout = prod_surface.DEFAULT_RETRY_TIMEOUT_SECONDS
    if "--retry-timeout" in tokens:
        idx = tokens.index("--retry-timeout")
        retry_timeout = float(tokens[idx + 1])
    # The check starts no request after its hard end: the retry window plus the margin that the code names.
    hard_end = prod_surface.hard_end_seconds(retry_timeout)
    assert check.timeout_seconds >= hard_end, (check.timeout_seconds, hard_end)


def test_checks_without_uv_sync_bootstrap_never_invoke_cold_uv_run() -> None:
    """Checks without `uv sync` bootstrap run in clean temp checkouts; cold `uv run` rebuilds 140+ packages and times out."""
    hooks = _load_hooks()
    for check in hooks.checks:
        cmd = " ".join(check.argv)
        if "uv sync" not in (check.bootstrap or ""):
            assert "uv run" not in cmd, f"{check.id} invokes `uv run` without `uv sync` bootstrap: {cmd}"

    for check_id in ("prod_surface", "nightly_verdicts"):
        row = next(r for r in hooks.checks if r.id == check_id)
        res = subprocess.run(
            ["sh", "-c", f"{row.argv[-1]} --help"],
            cwd=REPO_ROOT,
            env={"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin", "PYTHONSAFEPATH": "1"},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res.returncode == 0, res.stderr
        assert check_id in res.stdout


def test_tag_and_main_runs_of_one_commit_do_not_cancel_each_other() -> None:
    group = yaml.safe_load((WORKFLOWS / "ci-required.yml").read_text(encoding="utf-8"))["concurrency"]["group"]
    assert "github.ref_type" in group


def test_no_called_job_asks_for_more_than_any_caller_grants() -> None:
    """A called job above its caller grant fails the run at startup (#1878, 2026-11-25)."""
    req = yaml.safe_load((WORKFLOWS / "ci-required.yml").read_text(encoding="utf-8"))["jobs"]
    images = yaml.safe_load((WORKFLOWS / "release-images.yml").read_text(encoding="utf-8"))["jobs"]
    rank = {"none": 0, "read": 1, "write": 2}
    callers = [job for job in req.values() if job.get("uses") == "./.github/workflows/release-images.yml"]
    assert len(callers) == 3
    for name, job in images.items():
        for scope, level in (job.get("permissions") or {}).items():
            for caller in callers:
                granted = caller.get("permissions", {}).get(scope, "none")
                assert rank[level] <= rank[granted], (name, scope, level, granted)


def test_security_gate_runs_in_single_job() -> None:
    security = yaml.safe_load((WORKFLOWS / "security-gate.yml").read_text(encoding="utf-8"))
    assert list(security["jobs"]) == ["security-gate"]
    steps = security["jobs"]["security-gate"]["steps"]
    checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["fetch-depth"] == 0
    assert any(str(s.get("uses", "")).startswith("gitleaks/gitleaks-action@") for s in steps)
    assert any("Forbid moomoo trading APIs" in str(s.get("name", "")) for s in steps)


def test_ci_retry_uv_retries_transient_zip_header_and_fails_fast_on_lock_error(tmp_path: Path) -> None:
    script = REPO_ROOT / "scripts" / "ci_retry_uv.sh"
    assert os.access(script, os.X_OK), "scripts/ci_retry_uv.sh must be executable"

    count_file = tmp_path / "count.txt"
    log_file = tmp_path / "uv_calls.log"
    fake_uv = tmp_path / "uv"
    fake_uv.write_text(
        """#!/usr/bin/env python3
import os, pathlib, sys
log = pathlib.Path(os.environ["UV_LOG"])
with log.open("a", encoding="utf-8") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\\n")
mode = os.environ["UV_MODE"]
if sys.argv[1:3] == ["cache", "clean"]:
    sys.exit(0)
cnt_path = pathlib.Path(os.environ["UV_COUNT"])
n = int(cnt_path.read_text()) + 1 if cnt_path.exists() else 1
cnt_path.write_text(str(n))
if mode == "transient_then_ok":
    if n < 3:
        sys.stderr.write("error: Failed to download and build `infra2-sdk`\\n  Caused by: Encountered an unexpected header\\n")
        sys.exit(2)
    sys.exit(0)
if mode == "permanent":
    sys.stderr.write("error: The lockfile at `uv.lock` needs to be updated\\n")
    sys.exit(2)
sys.stderr.write("Invalid zip archive\\n")
sys.exit(2)
""",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    base_env = {
        **os.environ,
        "UV_BIN": str(fake_uv),
        "UV_LOG": str(log_file),
        "UV_COUNT": str(count_file),
        "CI_RETRY_UV_SLEEP_SECONDS": "0",
        "CI_RETRY_UV_MAX_RETRIES": "3",
    }

    res_ok = subprocess.run(
        [str(script), "--all-packages", "--frozen"],
        env={**base_env, "UV_MODE": "transient_then_ok"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ok.returncode == 0, res_ok.stderr
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert calls == [
        "sync --all-packages --frozen",
        "cache clean infra2-sdk",
        "sync --all-packages --frozen",
        "cache clean infra2-sdk",
        "sync --all-packages --frozen",
    ]

    count_file.unlink()
    log_file.unlink()
    res_perm = subprocess.run(
        [str(script), "--frozen"],
        env={**base_env, "UV_MODE": "permanent"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_perm.returncode == 2
    assert log_file.read_text(encoding="utf-8").splitlines() == ["sync --frozen"]

    count_file.unlink()
    log_file.unlink()
    res_exhausted = subprocess.run(
        [str(script), "--frozen"],
        env={**base_env, "UV_MODE": "always_transient"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_exhausted.returncode == 2
    sync_calls = [line for line in log_file.read_text(encoding="utf-8").splitlines() if line.startswith("sync ")]
    assert len(sync_calls) == 4  # 1 initial + 3 retries


def test_release_images_publish_and_promote_run_on_single_vm() -> None:
    """Publish and promote loop on 1 VM instead of fanning out 3 VMs while keeping build matrixed."""
    workflow = yaml.safe_load((WORKFLOWS / "release-images.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert "matrix" in jobs["build"]["strategy"]
    for job_name in ("publish", "promote"):
        assert "strategy" not in jobs[job_name], f"{job_name} should loop on one runner instead of matrix fanning out"
        assert jobs[job_name]["permissions"] == {"contents": "read", "packages": "write"}


def test_release_images_uses_ghcr_buildcache_with_login_before_build() -> None:
    """PR and main builds share the GHCR :buildcache registry tag, with cache-to restricted to candidate pushes."""
    workflow = yaml.safe_load((WORKFLOWS / "release-images.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["build"]["steps"]
    names = [step.get("name") for step in steps]
    login_idx = names.index("Log in to GHCR")
    build_idx = names.index("Build ${{ matrix.image }}")
    push_idx = names.index("Build and push candidate ${{ matrix.image }}")
    assert login_idx < build_idx < push_idx

    cache_step = next(step for step in steps if step.get("id") == "cache")
    assert ":buildcache" in cache_step["run"]
    assert "tr '[:upper:]' '[:lower:]'" in cache_step["run"]

    login_step = steps[login_idx]
    assert "pull_request.head.repo.fork" in login_step["if"]

    build_with = steps[build_idx]["with"]
    assert "type=registry" in build_with["cache-from"]
    assert "steps.cache.outputs.ref" in build_with["cache-from"]
    assert "cache-to" not in build_with

    push_with = steps[push_idx]["with"]
    assert push_with["cache-from"] == "type=registry,ref=${{ steps.cache.outputs.ref }}"
    assert push_with["cache-to"] == "type=registry,ref=${{ steps.cache.outputs.ref }},mode=max"
