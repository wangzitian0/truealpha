"""Contract checks for module 'Not here' boundaries (CF-11), 7-domain service surface, and doc drift (#1999)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract

ROOT = Path(__file__).resolve().parents[3]

_BOUNDED_DOCS = (
    "docs/service-surface.md",
    "docs/flywheel-deepening-and-backtest.md",
    "common/contracts/README.md",
    "common/factors/README.md",
    "common/runtime/README.md",
    "apps/data-engine/README.md",
    "apps/llm-service/README.md",
    "apps/app-web/README.md",
)

_EXPECTED_DOMAINS = ("panel", "strategy", "entities", "library", "auth", "admin", "system")
_STALE_PATTERNS = (
    ("mart.capture_status", re.compile(r"mart\.capture_status")),
    ("0-100 confidence scale", re.compile(r"\b0-100\b")),
)


def _not_here_bullets(markdown: str) -> list[str]:
    lines = markdown.splitlines()
    in_section = False
    bullets: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## "):
            in_section = stripped.lower() == "## not here"
            continue
        if in_section and stripped.startswith("- "):
            bullets.append(stripped[2:].strip())
    return bullets


def test_module_and_package_docs_declare_non_empty_not_here_boundaries() -> None:
    """CF-11: Every package README card and architecture module spec declares explicit 'Not here' exclusions."""
    for rel in _BOUNDED_DOCS:
        path = ROOT / rel
        assert path.is_file(), f"missing bounded documentation file: {rel}"
        bullets = _not_here_bullets(path.read_text(encoding="utf-8"))
        assert len(bullets) >= 2 and all(bullets), f"{rel} must define at least 2 '## Not here' bullet rules"


def test_service_surface_spec_covers_all_seven_domains() -> None:
    text = (ROOT / "docs" / "service-surface.md").read_text(encoding="utf-8")
    for domain in _EXPECTED_DOMAINS:
        assert f"`{domain}`" in text, f"docs/service-surface.md missing domain `{domain}`"


def test_active_harness_docs_and_skills_hold_no_retired_scale_or_dropped_table() -> None:
    targets = [
        ROOT / "AGENTS.md",
        ROOT / "init.md",
        *sorted((ROOT / ".agents" / "skills").rglob("SKILL.md")),
        *sorted((ROOT / ".claude" / "skills").rglob("SKILL.md")),
    ]
    for path in targets:
        rel = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        for label, pattern in _STALE_PATTERNS:
            assert not pattern.search(text), f"{rel} still references retired {label}"
