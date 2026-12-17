"""The data-engine manifest declares each variable that a deployed container receives (infra2#1823 criterion A).

infra2 gives the Dagster roles the OTel identity and the webserver port. The SDK and the
compose read these names, not the Settings model. The manifest must still declare them.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from data_engine.config import Settings
from infra2_sdk.config import RuntimeEnvKey

pytestmark = pytest.mark.contract

APP_DIR = Path(__file__).resolve().parents[1]
MANIFEST = APP_DIR / "required-env.generated.json"

#: The names that `infra2_sdk.telemetry.Telemetry.init` reads in `data_engine.dagster_defs`.
OTEL_NAMES = (
    RuntimeEnvKey.OTEL_EXPORTER_OTLP_ENDPOINT.value,
    RuntimeEnvKey.OTEL_SERVICE_NAME.value,
    RuntimeEnvKey.OTEL_RESOURCE_ATTRIBUTES.value,
)


def _fields() -> dict[str, dict[str, object]]:
    return {entry["env"]: entry for entry in json.loads(MANIFEST.read_text(encoding="utf-8"))["fields"]}


@pytest.mark.parametrize("name", [*OTEL_NAMES, RuntimeEnvKey.PORT.value])
def test_the_manifest_declares_the_name_as_a_code_default(name: str) -> None:
    entry = _fields().get(name)
    assert entry is not None, f"{name} reaches the container but the manifest does not declare it"
    assert entry["required"] is False
    assert entry["has_default"] is True


def test_the_otel_endpoint_default_keeps_telemetry_off() -> None:
    """`Telemetry.init` exports only when an endpoint is set; backend telemetry keys stay declared without browser vars."""
    assert Settings.model_fields["otel_exporter_otlp_endpoint"].default == ""
    assert _fields()["OTEL_EXPORTER_OTLP_ENDPOINT"]["empty_ok"] is True


def test_retired_and_misplaced_fields_are_removed_from_data_engine_manifest() -> None:
    fields = _fields()
    assert Settings.model_fields["port"].default == 3001
    assert "DAGSTER_WEBSERVER_PORT" not in fields
    assert "OPENPANEL_CLIENT_ID" not in fields
    for browser_var in (
        "NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT",
        "NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT",
        "NEXT_PUBLIC_GIT_SHA",
    ):
        assert browser_var not in fields
    assert "DAGSTER_POSTGRES_URL" in fields
    assert "S3_USE_PATH_STYLE" in fields
