"""Runtime dependency boundary."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from truealpha_runtime.checks import (
        GraphStoreCheck,
        ObjectStorageCheck,
        ProbeResult,
    )
    from truealpha_runtime.config import (
        CoreRuntimeSettings,
        ObjectStorageSettings,
        RuntimeSettings,
        database_url_field,
    )
    from truealpha_runtime.storage import S3RawObjectStore, StorageError
    from truealpha_runtime.tier import (
        EnvironmentTier,
        resolve_environment_tier,
    )

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "CoreRuntimeSettings": ("truealpha_runtime.config", "CoreRuntimeSettings"),
    "EnvironmentTier": ("truealpha_runtime.tier", "EnvironmentTier"),
    "GraphStoreCheck": ("truealpha_runtime.checks", "GraphStoreCheck"),
    "ObjectStorageCheck": ("truealpha_runtime.checks", "ObjectStorageCheck"),
    "ObjectStorageSettings": ("truealpha_runtime.config", "ObjectStorageSettings"),
    "ProbeResult": ("truealpha_runtime.checks", "ProbeResult"),
    "RuntimeSettings": ("truealpha_runtime.config", "RuntimeSettings"),
    "S3RawObjectStore": ("truealpha_runtime.storage", "S3RawObjectStore"),
    "StorageError": ("truealpha_runtime.storage", "StorageError"),
    "database_url_field": ("truealpha_runtime.config", "database_url_field"),
    "resolve_environment_tier": ("truealpha_runtime.tier", "resolve_environment_tier"),
}

__all__ = [
    "CoreRuntimeSettings",
    "EnvironmentTier",
    "GraphStoreCheck",
    "ObjectStorageCheck",
    "ObjectStorageSettings",
    "ProbeResult",
    "RuntimeSettings",
    "S3RawObjectStore",
    "StorageError",
    "database_url_field",
    "resolve_environment_tier",
]


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
