from cloudheal_ai.exceptions import ProviderConfigurationError
from cloudheal_ai.llm.providers.base import LLMProvider
from cloudheal_ai.llm.providers.config import ProviderId


class ProviderRegistry:
    """Stores provider adapters by stable vendor identifier."""

    def __init__(self) -> None:
        self._providers: dict[ProviderId, LLMProvider] = {}

    def register(
        self,
        provider_id: ProviderId | str,
        provider: LLMProvider,
        *,
        replace: bool = False,
    ) -> None:
        try:
            selected_id = ProviderId(provider_id)
        except ValueError as exc:
            raise ProviderConfigurationError(
                "Unknown LLM provider identifier"
            ) from exc

        if not isinstance(provider, LLMProvider):
            raise TypeError("provider must implement the LLMProvider protocol")
        if not all(
            callable(getattr(provider, method_name, None))
            for method_name in (
                "generate_diagnosis",
                "generate_remediation",
            )
        ):
            raise TypeError("provider methods must be callable")
        if selected_id in self._providers and not replace:
            raise ProviderConfigurationError(
                f"Provider {selected_id.value} is already registered"
            )
        self._providers[selected_id] = provider

    def get(self, provider_id: ProviderId | str) -> LLMProvider:
        try:
            selected_id = ProviderId(provider_id)
        except ValueError as exc:
            raise ProviderConfigurationError(
                "Unknown LLM provider identifier"
            ) from exc
        try:
            return self._providers[selected_id]
        except KeyError as exc:
            raise ProviderConfigurationError(
                f"Provider {selected_id.value} is not registered"
            ) from exc

    def contains(self, provider_id: ProviderId | str) -> bool:
        try:
            selected_id = ProviderId(provider_id)
        except ValueError:
            return False
        return selected_id in self._providers
