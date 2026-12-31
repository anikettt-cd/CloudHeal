import math
import os
from collections.abc import Mapping
from enum import StrEnum

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from cloudheal_ai.exceptions import ProviderConfigurationError


class ProviderId(StrEnum):
    GROQ = "groq"
    GEMINI = "gemini"
    CEREBRAS = "cerebras"
    OPENAI = "openai"


_PROVIDER_ENV_PREFIX: dict[ProviderId, str] = {
    ProviderId.GROQ: "GROQ",
    ProviderId.GEMINI: "GEMINI",
    ProviderId.CEREBRAS: "CEREBRAS",
    ProviderId.OPENAI: "OPENAI",
}
_PROVIDER_ORDER = {
    provider_id: index
    for index, provider_id in enumerate(ProviderId)
}
DEFAULT_PROVIDER_TIMEOUT_SECONDS = 30.0


class ProviderConfig(BaseModel):
    """Runtime settings for one provider adapter.

    API keys are loaded from the provider's expected environment variable and
    kept as a masked secret. They are excluded from serialization.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider_id: ProviderId
    model_name: StrictStr = ""
    enabled: StrictBool = True
    priority: StrictInt = 0
    timeout_seconds: float = Field(
        default=DEFAULT_PROVIDER_TIMEOUT_SECONDS,
        gt=0,
        allow_inf_nan=False,
    )
    api_key: SecretStr | None = Field(
        default=None,
        exclude=True,
        repr=False,
    )

    @field_validator("timeout_seconds", mode="before")
    @classmethod
    def reject_invalid_timeout_types(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("timeout_seconds must be a finite positive number")
        if not math.isfinite(value):
            raise ValueError("timeout_seconds must be a finite positive number")
        return value

    @model_validator(mode="after")
    def require_model_for_enabled_provider(self):
        if self.enabled and not self.model_name.strip():
            raise ValueError("Enabled providers require a model name")
        if self.enabled and self.api_key is None:
            raise ValueError("Enabled providers require an API key")
        if (
            self.api_key is not None
            and not self.api_key.get_secret_value().strip()
        ):
            raise ValueError("API keys must not be blank")
        return self

    @property
    def api_key_env(self) -> str:
        return f"{_PROVIDER_ENV_PREFIX[self.provider_id]}_API_KEY"

    @classmethod
    def from_environment(
        cls,
        provider_id: ProviderId | str,
        *,
        model_name: str | None = None,
        enabled: bool | None = None,
        priority: int | None = None,
        timeout_seconds: float | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> "ProviderConfig":
        try:
            selected_provider = ProviderId(provider_id)
        except ValueError as exc:
            raise ProviderConfigurationError(
                "Unknown LLM provider identifier"
            ) from exc

        environment = os.environ if environ is None else environ
        prefix = _PROVIDER_ENV_PREFIX[selected_provider]
        api_key_env = f"{prefix}_API_KEY"
        raw_api_key = environment.get(api_key_env)
        api_key = (
            SecretStr(raw_api_key)
            if raw_api_key is not None and raw_api_key.strip()
            else None
        )

        if enabled is None:
            raw_enabled = environment.get(f"{prefix}_ENABLED")
            if raw_enabled is None:
                enabled = api_key is not None
            else:
                enabled = cls._parse_enabled(raw_enabled, selected_provider)
        if enabled and api_key is None:
            raise ProviderConfigurationError(
                f"{api_key_env} is required for an enabled provider"
            )
        if not enabled:
            api_key = None

        selected_model = (
            model_name
            if model_name is not None
            else environment.get(f"{prefix}_MODEL", "")
        )
        selected_priority = priority
        if selected_priority is None:
            raw_priority = environment.get(f"{prefix}_PRIORITY")
            if raw_priority is None:
                selected_priority = _PROVIDER_ORDER[selected_provider]
            else:
                try:
                    selected_priority = int(raw_priority)
                except ValueError as exc:
                    raise ProviderConfigurationError(
                        f"Invalid priority for {selected_provider.value}"
                    ) from exc

        selected_timeout = timeout_seconds
        if selected_timeout is None:
            raw_timeout = environment.get(f"{prefix}_TIMEOUT_SECONDS")
            if raw_timeout is None:
                selected_timeout = DEFAULT_PROVIDER_TIMEOUT_SECONDS
            else:
                try:
                    selected_timeout = float(raw_timeout)
                except ValueError as exc:
                    raise ProviderConfigurationError(
                        f"Invalid timeout for {selected_provider.value}"
                    ) from exc
        if (
            isinstance(selected_timeout, bool)
            or not isinstance(selected_timeout, (int, float))
            or not math.isfinite(selected_timeout)
            or selected_timeout <= 0
        ):
            raise ProviderConfigurationError(
                f"Invalid timeout for {selected_provider.value}"
            )

        try:
            return cls(
                provider_id=selected_provider,
                model_name=selected_model,
                enabled=enabled,
                priority=selected_priority,
                timeout_seconds=selected_timeout,
                api_key=api_key,
            )
        except ValueError as exc:
            raise ProviderConfigurationError(
                f"Invalid configuration for {selected_provider.value}"
            ) from exc

    @staticmethod
    def _parse_enabled(value: str, provider_id: ProviderId) -> bool:
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
        raise ProviderConfigurationError(
            f"Invalid enabled setting for {provider_id.value}"
        )
