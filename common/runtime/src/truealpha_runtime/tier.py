"""Lightweight environment-tier resolution (stdlib + infra2_sdk.config only).

Kept separate from ``truealpha_runtime.config`` so ``infra2`` hook-venv scripts
(which install only ``infra2-sdk``, without ``pydantic-settings``) can resolve
deployment tiers without importing settings, database, or storage stacks.
"""

from __future__ import annotations

import re

from infra2_sdk.config import EnvironmentTier
from infra2_sdk.config import resolve_tier as _resolve_tier

DEPLOYED_TIERS = (
    EnvironmentTier.PREVIEW,
    EnvironmentTier.STAGING,
    EnvironmentTier.PRODUCTION,
)
_DEPLOYED_TIERS = frozenset(DEPLOYED_TIERS)

_PREVIEW_SLOT_RE = re.compile(
    r"\A(?:canary|branch-[a-z0-9][a-z0-9._-]*|commit-[0-9a-f]{7,40}|tag-v[0-9]+-[0-9]+-[0-9]+)\Z"
)


def is_deployed_tier(tier: EnvironmentTier) -> bool:
    return tier in _DEPLOYED_TIERS


def _is_preview_slot(environment: str) -> bool:
    """Match infra2 preview slot names until infra2 sends ENVIRONMENT=preview (#514)."""
    cleaned = environment.strip().lower().removeprefix("preview/")
    return bool(_PREVIEW_SLOT_RE.match(cleaned))


def resolve_environment_tier(environment: str, *, github_actions: bool = False) -> EnvironmentTier:
    if isinstance(environment, str) and _is_preview_slot(environment):
        return EnvironmentTier.PREVIEW
    try:
        return _resolve_tier(environment, github_actions=github_actions)
    except ValueError:
        raise ValueError(f"unknown ENVIRONMENT: {environment!r}") from None


__all__ = [
    "DEPLOYED_TIERS",
    "EnvironmentTier",
    "is_deployed_tier",
    "resolve_environment_tier",
]
