"""Package-layer import DAG guard for contracts, factors, and runtime (CF-4)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract

_REPO_ROOT = Path(__file__).resolve().parents[3]

_LAYER_RULES: tuple[tuple[str, Path, frozenset[str]], ...] = (
    (
        "common/contracts/src",
        _REPO_ROOT / "common" / "contracts" / "src",
        frozenset(
            {
                "psycopg",
                "psycopg_pool",
                "boto3",
                "httpx",
                "urllib.request",
                "polars",
                "dagster",
                "fastapi",
                "factors",
                "truealpha_runtime",
                "truealpha_tools",
                "data_engine",
                "llm_service",
            }
        ),
    ),
    (
        "common/factors/src",
        _REPO_ROOT / "common" / "factors" / "src",
        frozenset(
            {
                "psycopg",
                "psycopg_pool",
                "boto3",
                "httpx",
                "urllib.request",
                "dagster",
                "fastapi",
                "truealpha_runtime",
                "truealpha_tools",
                "data_engine",
                "llm_service",
            }
        ),
    ),
    (
        "common/runtime/src",
        _REPO_ROOT / "common" / "runtime" / "src",
        frozenset(
            {
                "factors",
                "data_engine",
                "llm_service",
                "dagster",
                "urllib.request",
            }
        ),
    ),
)


def _imported_targets(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def _matches_forbidden(target: str, forbidden: str) -> bool:
    return target == forbidden or target.startswith(f"{forbidden}.")


def test_package_layers_obey_unidirectional_import_dag() -> None:
    """CF-4: Enforce unidirectional layer boundaries without DB, HTTP, or reverse imports."""
    violations: list[str] = []
    for layer_name, src_root, forbidden_prefixes in _LAYER_RULES:
        assert src_root.is_dir(), f"Missing package source root {src_root}"
        for py_file in sorted(src_root.rglob("*.py")):
            targets = _imported_targets(py_file)
            for target in sorted(targets):
                for prefix in sorted(forbidden_prefixes):
                    if _matches_forbidden(target, prefix):
                        rel = py_file.relative_to(_REPO_ROOT)
                        violations.append(f"{rel} [{layer_name}] imports forbidden {target!r}")
    assert not violations, "Package import DAG violations detected:\n" + "\n".join(violations)


def test_factors_has_no_entity_resolution_sql_module() -> None:
    """CF-4: Entity resolution SQL belongs in apps/data-engine, never common/factors."""
    assert not (_REPO_ROOT / "common" / "factors" / "src" / "factors" / "shared" / "entity_resolution.py").exists()
