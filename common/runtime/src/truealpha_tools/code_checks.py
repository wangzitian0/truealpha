"""Fast code, manifest, and conformance checks executed by ``Makefile`` and CI."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

CONFORMANCE_SCRIPTS: tuple[str, ...] = (
    "common/contracts/conformance/export_environment_contract.py",
    "common/contracts/conformance/export_strategy_definitions.py",
    "common/contracts/conformance/export_confidence_bands.py",
)

REVIEW_CHECKLIST = """
== read the diff against these six ==
  1 fragile parsing      index/split/grep-head/regex that a rename or a flag breaks
  2 names its contract    every new failure says WHICH property broke, not KeyError
  3 stale prose           comments and docstrings that describe the old behaviour
  4 injection / quoting   values reaching a shell, a URL or SQL
  5 fail-open             || true, empty fallbacks, degraded paths that report success
  6 blast radius          permissions, credentials, what a token can reach
""".strip("\n")


def _tool_bin(name: str) -> str:
    candidate = Path(sys.executable).resolve().parent / name
    return str(candidate) if candidate.is_file() else name


def _run(label: str, argv: Sequence[str], *, cwd: Path) -> bool:
    proc = subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, check=False)
    if proc.returncode == 0:
        print(f"  ok    {label}")
        return True
    print(f"  FAIL  {label}")
    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part.strip())
    for line in combined.splitlines()[-15:]:
        print(f"        {line}")
    return False


def _git_lines(repo: Path, *args: str) -> list[str]:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def collect_changed_files(repo: Path, base: str, *, include_deleted: bool = False) -> list[str]:
    """Return sorted paths modified against ``base``, staged, unstaged, or untracked."""
    candidates: set[str] = set()
    diff_flags = ("--no-renames",) if include_deleted else ()
    for git_args in (
        ("diff", *diff_flags, "--name-only", f"{base}...HEAD"),
        ("diff", *diff_flags, "--name-only"),
        ("diff", *diff_flags, "--cached", "--name-only"),
        ("ls-files", "--others", "--exclude-standard"),
    ):
        candidates.update(_git_lines(repo, *git_args))
    if include_deleted:
        return sorted(candidates)
    return sorted(rel for rel in candidates if (repo / rel).is_file())


def run_diff_lint(repo: Path, *, base: str = "origin/main") -> int:
    """Run fast syntax and lint checks across files changed relative to ``base``."""
    import yaml

    verify = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", base],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    if verify.returncode != 0:
        print(f"diff-lint: no such ref {base}", file=sys.stderr)
        return 2

    changed = collect_changed_files(repo, base)
    if not changed:
        print(f"diff-lint: nothing changed against {base} -- skipping diff-scoped lint")
        return 0

    print(f"== changed vs {base} ({len(changed)} files) ==")
    ok = True
    py_files = [path for path in changed if path.endswith(".py")]
    if py_files:
        ok &= _run(
            "ruff check (changed files)",
            [_tool_bin("ruff"), "check", "--force-exclude", *py_files],
            cwd=repo,
        )

    for path in changed:
        if path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml")):
            try:
                yaml.safe_load((repo / path).read_text(encoding="utf-8"))
                print(f"  ok    yaml parses: {path}")
            except Exception as exc:  # noqa: BLE001
                print(f"  FAIL  yaml parses: {path}\n        {exc}")
                ok = False
        if path.endswith(".sh"):
            ok &= _run(f"bash -n: {path}", ["bash", "-n", path], cwd=repo)

    print()
    print(REVIEW_CHECKLIST)
    return 0 if ok else 1


_TRADE_CTX = "|".join(f"Open{prefix}TradeContext" for prefix in ("Sec", "Future", "Crypto", "HK", "US", "CN"))
_TRADE_OPS = "|".join(
    f"{verb}_{obj}" for verb, obj in (("place", "order"), ("modify", "order"), ("cancel", "order"), ("unlock", "trade"))
)
_NO_TRADE_API_PATTERN = f"{_TRADE_CTX}|(^|[^[:alnum:]_])({_TRADE_OPS})([^[:alnum:]_]|$)"
_NO_TRADE_API_EXCLUDES: tuple[str, ...] = (
    ":(exclude)AGENTS.md",
    ":(exclude)init.md",
    ":(exclude).pre-commit-config.yaml",
)
_WEB_SRC_SUFFIXES = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})
_PROCESS_ENV_DOT_RE = re.compile(r"\bprocess\.env\.([A-Z][A-Z0-9_]*)\b")
_PROCESS_ENV_BRACKET_RE = re.compile(r"""\bprocess\.env\[\s*["']([A-Z][A-Z0-9_]*)["']\s*\]""")
_ENV_ALIAS_RE = re.compile(r"\b(?:const|let|var)\s+env\s*=\s*process\.env\b")
_ALIAS_ENV_DOT_RE = re.compile(r"\benv\.([A-Z][A-Z0-9_]*)\b")
_ALIAS_ENV_BRACKET_RE = re.compile(r"""\benv\[\s*["']([A-Z][A-Z0-9_]*)["']\s*\]""")


def _check_web_process_env(repo: Path) -> bool:
    """Verify every env key read under apps/app-web/src is declared in required-env.manifest.json."""
    manifest_path = repo / "apps" / "app-web" / "required-env.manifest.json"
    declared = {str(field["env"]) for field in json.loads(manifest_path.read_text(encoding="utf-8")).get("fields", ())}
    missing: list[str] = []
    src_root = repo / "apps" / "app-web" / "src"
    for ts_file in sorted(src_root.rglob("*")):
        if not ts_file.is_file() or ts_file.suffix not in _WEB_SRC_SUFFIXES:
            continue
        rel = ts_file.relative_to(repo).as_posix()
        text = ts_file.read_text(encoding="utf-8")
        refs = set(_PROCESS_ENV_DOT_RE.findall(text)) | set(_PROCESS_ENV_BRACKET_RE.findall(text))
        if _ENV_ALIAS_RE.search(text):
            refs |= set(_ALIAS_ENV_DOT_RE.findall(text)) | set(_ALIAS_ENV_BRACKET_RE.findall(text))
        for key in sorted(refs - declared):
            missing.append(f"{rel}:{key}")
    if missing:
        print(
            f"  FAIL  app-web process.env missing from required-env.manifest.json: {', '.join(missing)}",
            file=sys.stderr,
        )
        return False
    print("  ok    app-web process.env keys covered by required-env.manifest.json")
    return True


def run_no_trade_api(repo: Path) -> int:
    """Forbid Moomoo trading/order contexts and calls anywhere outside docs/gate exclusions."""
    proc = subprocess.run(
        ["git", "grep", "-InE", _NO_TRADE_API_PATTERN, "--", ".", *_NO_TRADE_API_EXCLUDES],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 1:
        print("  ok    no-trade-api")
        return 0
    print("  FAIL  no-trade-api")
    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part.strip())
    for line in combined.splitlines()[:15]:
        print(f"        {line}")
    return 1


def _check_runtime_hooks_manifest(repo: Path) -> bool:
    """Validate runtime-hooks.manifest.json structure directly without deprecated SDK doctor."""
    path = repo / "runtime-hooks.manifest.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"  FAIL  runtime-hooks.manifest.json: unreadable ({exc})", file=sys.stderr)
        return False
    if not isinstance(data, dict) or data.get("schema_version") != 3 or not isinstance(data.get("service"), str):
        print("  FAIL  runtime-hooks.manifest.json: expected schema_version=3 and string service", file=sys.stderr)
        return False
    checks = data.get("checks")
    if not isinstance(checks, list) or not checks:
        print("  FAIL  runtime-hooks.manifest.json: checks must be a non-empty list", file=sys.stderr)
        return False
    seen_ids: set[str] = set()
    for entry in checks:
        if not isinstance(entry, dict):
            print("  FAIL  runtime-hooks.manifest.json: each check must be an object", file=sys.stderr)
            return False
        check_id = entry.get("id")
        argv = entry.get("argv")
        cells = entry.get("cells")
        timeout = entry.get("timeout_seconds")
        if (
            not isinstance(check_id, str)
            or not check_id.strip()
            or check_id in seen_ids
            or not isinstance(argv, list)
            or not argv
            or not all(isinstance(part, str) and part for part in argv)
            or not isinstance(cells, list)
            or not all(isinstance(cell, str) and cell.strip() for cell in cells)
            or isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or timeout <= 0
        ):
            print(f"  FAIL  runtime-hooks.manifest.json: invalid check entry {check_id!r}", file=sys.stderr)
            return False
        seen_ids.add(check_id)
    print(f"  ok    runtime-hooks.manifest.json ({len(seen_ids)} checks)")
    return True


def run_env_manifests(repo: Path) -> int:
    """Validate service env manifests, web manifest, and runtime-hooks JSON."""
    ok = True
    ok &= _run(
        "env manifest: data-engine",
        [
            sys.executable,
            "-m",
            "infra2_sdk.config",
            "check",
            "data_engine.config:Settings",
            "--source",
            "apps/data-engine",
            "--include-shared-env",
            "runtime_identity",
            "--json",
            "apps/data-engine/required-env.generated.json",
        ],
        cwd=repo,
    )
    ok &= _run(
        "env manifest: llm-service",
        [
            sys.executable,
            "-m",
            "infra2_sdk.config",
            "check",
            "llm_service.config:Settings",
            "--source",
            "apps/llm-service",
            "--include-shared-env",
            "runtime_identity",
            "--json",
            "apps/llm-service/required-env.generated.json",
        ],
        cwd=repo,
    )
    ok &= _run(
        "env manifest: cross-service parity",
        [
            sys.executable,
            "-m",
            "infra2_sdk.config",
            "check-manifest",
            "apps/llm-service/required-env.generated.json",
            "--against",
            "apps/data-engine/required-env.generated.json",
            "--against",
            "apps/app-web/required-env.manifest.json",
        ],
        cwd=repo,
    )
    ok &= _run(
        "env manifest: app-web",
        [
            sys.executable,
            "-m",
            "infra2_sdk.config",
            "check-manifest",
            "apps/app-web/required-env.manifest.json",
        ],
        cwd=repo,
    )
    ok &= _check_runtime_hooks_manifest(repo)
    ok &= _check_web_process_env(repo)
    return 0 if ok else 1


def _has_valid_diff_base(repo: Path, base: str) -> bool:
    for git_args in (
        ("git", "rev-parse", "--verify", "--quiet", base),
        ("git", "merge-base", base, "HEAD"),
    ):
        proc = subprocess.run(list(git_args), cwd=repo, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return False
    return True


def run_web_typecheck(repo: Path, *, base: str = "origin/main", all_files: bool = False) -> int:
    """Run Next.js typegen + TypeScript typecheck in apps/app-web (diff-scoped unless all_files)."""
    if not all_files and _has_valid_diff_base(repo, base):
        changed = collect_changed_files(repo, base, include_deleted=True)
        if not any(path.startswith("apps/app-web/") for path in changed):
            print(f"  ok    web: typecheck skipped (no apps/app-web/ changes vs {base})")
            return 0
    web_dir = repo / "apps" / "app-web"
    bun_bin = shutil.which("bun")
    if not bun_bin:
        print("  FAIL  web: typecheck\n        bun executable not found on PATH")
        return 1
    if not (web_dir / "node_modules").is_dir():
        print(
            "  FAIL  web: typecheck\n"
            "        apps/app-web/node_modules missing; run 'cd apps/app-web && bun install --frozen-lockfile'"
        )
        return 1
    ok = _run("web: typecheck", [bun_bin, "run", "typecheck"], cwd=web_dir)
    return 0 if ok else 1


def run_contract_conformance(repo: Path) -> int:
    """Verify cross-language generated contracts stay synchronized with their schemas."""
    ok = True
    for script in CONFORMANCE_SCRIPTS:
        ok &= _run(f"contract: {Path(script).stem}", [sys.executable, script, "--check"], cwd=repo)
    return 0 if ok else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    diff_p = sub.add_parser("diff-lint", help="Check changed Python, workflow YAML, and shell files.")
    diff_p.add_argument("--base", default="origin/main")
    diff_p.add_argument("--repo", type=Path, default=Path("."))

    env_p = sub.add_parser("env-manifests", help="Validate generated env manifests and runtime hooks.")
    env_p.add_argument("--repo", type=Path, default=Path("."))

    conf_p = sub.add_parser("contract-conformance", help="Check contract conformance artifacts.")
    conf_p.add_argument("--repo", type=Path, default=Path("."))

    trade_p = sub.add_parser("no-trade-api", help="Forbid Moomoo trading/order contexts and calls.")
    trade_p.add_argument("--repo", type=Path, default=Path("."))

    web_tc = sub.add_parser("web-typecheck", help="Run apps/app-web tsc typecheck.")
    web_tc.add_argument("--base", default="origin/main")
    web_tc.add_argument("--all", action="store_true", dest="all_files")
    web_tc.add_argument("--repo", type=Path, default=Path("."))

    batch_p = sub.add_parser("batch", help="Run multiple code_checks subcommands in one process.")
    batch_p.add_argument("--base", default="origin/main")
    batch_p.add_argument("--all", action="store_true", dest="all_files")
    batch_p.add_argument("--repo", type=Path, default=Path("."))
    batch_p.add_argument(
        "checks",
        nargs="+",
        choices=("diff-lint", "no-trade-api", "env-manifests", "contract-conformance", "web-typecheck"),
    )

    args = parser.parse_args(list(argv) if argv is not None else None)
    repo = args.repo.resolve()
    runners: dict[str, Callable[[], int]] = {
        "diff-lint": lambda: run_diff_lint(repo, base=args.base),
        "no-trade-api": lambda: run_no_trade_api(repo),
        "env-manifests": lambda: run_env_manifests(repo),
        "contract-conformance": lambda: run_contract_conformance(repo),
        "web-typecheck": lambda: run_web_typecheck(repo, base=args.base, all_files=args.all_files),
    }
    if args.command == "batch":
        worst = 0
        for check_name in args.checks:
            rc = runners[check_name]()
            if rc != 0:
                worst = rc
                break
        return worst
    return runners[args.command]()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
