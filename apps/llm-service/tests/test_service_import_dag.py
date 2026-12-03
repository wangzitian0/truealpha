"""AST import DAG guard enforcing zero cross-domain service coupling (CF-10)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "llm_service"
RESEARCH_SERVICES = frozenset({"panel_service", "strategy_service", "entities_service", "library_service"})
ALL_DOMAIN_SERVICES = RESEARCH_SERVICES | frozenset({"admin_service", "auth_service"})


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
    return found


def test_domain_services_have_zero_sibling_cross_imports() -> None:
    """CF-10: Shared mart read primitives live in services/_mart.py; domain services never import sibling services."""
    services_dir = SRC_ROOT / "services"
    for svc_name in sorted(ALL_DOMAIN_SERVICES):
        path = services_dir / f"{svc_name}.py"
        imports = _imported_modules(path)
        forbidden = {
            mod
            for mod in imports
            if mod.startswith("llm_service.services.")
            and mod.removeprefix("llm_service.services.") in (ALL_DOMAIN_SERVICES - {svc_name})
        }
        assert not forbidden, (
            f"{svc_name}.py imports sibling services {sorted(forbidden)}; move shared code to _mart.py"
        )


def test_api_routers_and_mcp_modules_bind_only_own_domain_service() -> None:
    """CF-10: api/v1/<d>.py and mcp/<d>.py each import only services.<d>_service (plus auth_service where allowed)."""
    domains = ("panel", "strategy", "entities", "library", "admin")
    for domain in domains:
        own_svc = f"{domain}_service"
        api_imports = _imported_modules(SRC_ROOT / "api" / "v1" / f"{domain}.py")
        bad_api = {
            mod
            for mod in api_imports
            if mod.startswith("llm_service.services.")
            and mod.removeprefix("llm_service.services.") in (ALL_DOMAIN_SERVICES - {own_svc, "auth_service"})
        }
        assert not bad_api, f"api/v1/{domain}.py imports foreign domain service(s): {sorted(bad_api)}"

        mcp_imports = _imported_modules(SRC_ROOT / "mcp" / f"{domain}.py")
        bad_mcp = {
            mod
            for mod in mcp_imports
            if mod.startswith("llm_service.services.")
            and mod.removeprefix("llm_service.services.") in (ALL_DOMAIN_SERVICES - {own_svc, "auth_service"})
        }
        assert not bad_mcp, f"mcp/{domain}.py imports foreign domain service(s): {sorted(bad_mcp)}"
