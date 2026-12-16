from typing import Literal

from infra2_sdk.config import RuntimeEnvKey
from infra2_sdk.llm import LlmSettings
from truealpha_contracts.common import CaptureEnvironment
from truealpha_runtime import RuntimeSettings, database_url_field
from truealpha_runtime.config import DEPLOYED_TIERS
from truealpha_runtime.config import _schema_field as _f

LLM_API_KEY_ENV = RuntimeEnvKey.LLM_API_KEY.value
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
    release_id: str = _f(
        "", "release", empty_ok=True, required_in=DEPLOYED_TIERS, validation_alias=RuntimeEnvKey.RELEASE_ID.value
    )
    image_digest: str = _f(
        "", "release", empty_ok=True, required_in=DEPLOYED_TIERS, validation_alias=RuntimeEnvKey.IMAGE_DIGEST.value
    )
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
    llm_base_url: str = _f(
        _DEFAULT_LLM_BASE_URL, "llm", empty_ok=True, validation_alias=RuntimeEnvKey.LLM_BASE_URL.value
    )
    llm_small_model: str = _f(_DEFAULT_LLM_SMALL_MODEL, "llm", validation_alias=RuntimeEnvKey.LLM_SMALL_MODEL.value)
    llm_large_model: str = _f("", "llm", empty_ok=True, validation_alias=RuntimeEnvKey.LLM_LARGE_MODEL.value)
    llm_provider: str = _f(_DEFAULT_LLM_PROVIDER, "llm", validation_alias=RuntimeEnvKey.LLM_PROVIDER.value)
    # Dagster reads these two names itself; the Settings model only declares them in the manifest.
    # The image sets DAGSTER_HOME (Dockerfile). The infra2 entrypoint derives DAGSTER_POSTGRES_URL
    # from DATABASE_URL with the search path `dagster` (dagster.yaml).
    dagster_home: str = _f("/opt/dagster", "dagster")
    dagster_postgres_url: str = _f("", "dagster", empty_ok=True, sensitive=True)
    port: int = _f(3001, "runtime", validation_alias=RuntimeEnvKey.PORT.value)
    otel_service_name: str = _f("truealpha", "telemetry", validation_alias=RuntimeEnvKey.OTEL_SERVICE_NAME.value)

    def to_llm_settings(self, *, small_model: str | None = None) -> LlmSettings:
        """Build an SDK ``LlmSettings`` instance from canonical ``Settings`` values."""
        return LlmSettings(
            provider=self.llm_provider,
            base_url=self.llm_base_url,
            api_key=self.llm_api_key,
            small_model=(small_model or "").strip() or self.llm_small_model,
            large_model=self.llm_large_model,
        )


settings = Settings()

__all__ = ["RuntimeEnvKey", "Settings", "settings"]
