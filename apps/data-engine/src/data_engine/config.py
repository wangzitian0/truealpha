from typing import Literal

from infra2_sdk.config import RuntimeEnvKey
from truealpha_contracts.common import CaptureEnvironment
from truealpha_runtime import RuntimeSettings, database_url_field
from truealpha_runtime.config import DEPLOYED_TIERS
from truealpha_runtime.config import _schema_field as _f

LLM_API_KEY_ENV = "LLM_API_KEY"
_DEFAULT_LLM_PROVIDER = "zai"
_DEFAULT_LLM_BASE_URL = ""
_DEFAULT_LLM_SMALL_MODEL = "glm-5.3-flash"


class Settings(RuntimeSettings):
    """Data-source settings layered on the runtime contract."""

    @property
    def llm_api_key_env(self) -> str:
        return LLM_API_KEY_ENV

    @property
    def capture_environment(self) -> CaptureEnvironment:
        return CaptureEnvironment(self.environment_tier.value)

    # Active release_id contract shared with infra2 20.data_engine.
    release_id: str = _f("", "release", required_in=DEPLOYED_TIERS)
    image_digest: str = _f("", "release", required_in=DEPLOYED_TIERS)
    configuration_sha256: str = _f(
        "",
        "release",
        required_in=DEPLOYED_TIERS,
        validation_alias=RuntimeEnvKey.CONFIGURATION_SHA256.value,
    )
    capture_approved_by: str = _f(
        "",
        "release",
        required_in=DEPLOYED_TIERS,
        validation_alias="CAPTURE_APPROVED_BY",
    )
    database_url: str = database_url_field()
    sec_user_agent: str = _f("", "sec", required_in=DEPLOYED_TIERS)
    moomoo_opend_host: str = _f("", "moomoo", empty_ok=True)
    moomoo_opend_port: int = _f(0, "moomoo")
    moomoo_kline_origin_enabled: bool = _f(False, "moomoo")
    moomoo_financials_origin_enabled: bool = _f(False, "moomoo")
    openfigi_api_key: str = _f("", "vendors", empty_ok=True, sensitive=True)
    twelve_data_api_key: str = _f("", "vendors", empty_ok=True, sensitive=True)
    external_call_ledger: Literal["postgres", "off"] = _f("postgres", "runtime")
    llm_api_key: str = _f("", "llm", validation_alias=LLM_API_KEY_ENV, empty_ok=True, sensitive=True)
    llm_base_url: str = _f(_DEFAULT_LLM_BASE_URL, "llm", empty_ok=True)
    llm_small_model: str = _f(_DEFAULT_LLM_SMALL_MODEL, "llm")
    llm_large_model: str = _f("", "llm", empty_ok=True)
    llm_provider: str = _f(_DEFAULT_LLM_PROVIDER, "llm")
    # Dagster reads these two names itself; the Settings model only declares them in the manifest.
    # The image sets DAGSTER_HOME (Dockerfile). The infra2 entrypoint derives DAGSTER_POSTGRES_URL
    # from DATABASE_URL with the search path `dagster` (dagster.yaml).
    dagster_home: str = _f("/opt/dagster", "dagster")
    dagster_postgres_url: str = _f("", "dagster", empty_ok=True, sensitive=True)
    # The compose gives the webserver role this port; the image CMD uses 3001 (Dockerfile).
    dagster_webserver_port: int = _f(3001, "dagster")
    # infra2_sdk.telemetry.Telemetry.init reads these three names itself (dagster_defs.py).
    # An empty endpoint keeps telemetry off. The service name defaults to "truealpha".
    otel_exporter_otlp_endpoint: str = _f("", "otel", empty_ok=True)
    otel_service_name: str = _f("truealpha", "otel")
    otel_resource_attributes: str = _f("", "otel", empty_ok=True)
    infra_service_id: str = _f("", "runtime", empty_ok=True)
    service_version: str = _f("", "runtime", empty_ok=True)


settings = Settings()

__all__ = ["RuntimeEnvKey", "Settings", "settings"]
