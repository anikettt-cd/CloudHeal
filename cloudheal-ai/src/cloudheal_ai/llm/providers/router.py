import asyncio
import time
from collections.abc import Callable
from enum import StrEnum
from typing import TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    model_validator,
)

from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.exceptions import (
    MalformedProviderResponseError,
    PermanentProviderError,
    ProviderConfigurationError,
    ProviderFallbackExhaustedError,
    ProviderAuthenticationError,
    ProviderClientError,
    ProviderNetworkError,
    ProviderRateLimitError,
    ProviderServerError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    ProviderError,
    RetryableProviderError,
)
from cloudheal_ai.llm.providers.base import LLMProvider
from cloudheal_ai.llm.providers.config import ProviderConfig, ProviderId
from cloudheal_ai.llm.providers.models import (
    ProviderIncidentRequest,
    ProviderRemediationRequest,
)
from cloudheal_ai.llm.providers.registry import ProviderRegistry
from cloudheal_ai.planning.models import RemediationProposal


_RequestT = TypeVar(
    "_RequestT",
    ProviderIncidentRequest,
    ProviderRemediationRequest,
)
_ResponseT = TypeVar(
    "_ResponseT",
    DiagnosisResult,
    RemediationProposal,
)
_PROVIDER_ORDER = {
    provider_id: index
    for index, provider_id in enumerate(ProviderId)
}


class ProviderFailureCategory(StrEnum):
    RATE_LIMIT = "rate_limit"
    NETWORK = "network"
    SERVER_ERROR = "server_error"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    MALFORMED_RESPONSE = "malformed_response"
    AUTHENTICATION = "authentication"
    CONFIGURATION = "configuration"
    CLIENT_ERROR = "client_error"
    PROVIDER_ERROR = "provider_error"
    PERMANENT_PROVIDER_ERROR = "permanent_provider_error"
    UNEXPECTED_ERROR = "unexpected_error"


class ProviderAttempt(BaseModel):
    """Redacted, metadata-only record for one provider invocation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider_id: ProviderId
    model_id: StrictStr = Field(min_length=1)
    attempt_number: StrictInt = Field(ge=1)
    success: StrictBool
    failure_category: ProviderFailureCategory | None = None
    latency_seconds: float = Field(ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_outcome_category(self):
        if self.success == (self.failure_category is not None):
            raise ValueError(
                "Successful attempts must not have a failure category, "
                "and failed attempts must have one"
            )
        return self


ProviderAttemptObserver = Callable[[ProviderAttempt], None]


class ProviderRouter:
    """Routes each advisory request through a bounded provider fallback list."""

    def __init__(
        self,
        registry: ProviderRegistry,
        configurations: tuple[ProviderConfig, ...]
        | list[ProviderConfig],
        *,
        attempt_observer: ProviderAttemptObserver | None = None,
    ) -> None:
        if not isinstance(registry, ProviderRegistry):
            raise TypeError("registry must be a ProviderRegistry")
        if any(
            not isinstance(config, ProviderConfig)
            for config in configurations
        ):
            raise TypeError("configurations must contain ProviderConfig items")

        provider_ids = [config.provider_id for config in configurations]
        if len(provider_ids) != len(set(provider_ids)):
            raise ProviderConfigurationError(
                "Provider configurations must have unique identifiers"
            )

        self._registry = registry
        self._configurations = tuple(
            sorted(
                configurations,
                key=lambda config: (
                    config.priority,
                    _PROVIDER_ORDER[config.provider_id],
                ),
            )
        )
        if attempt_observer is not None and not callable(attempt_observer):
            raise TypeError("attempt_observer must be callable")
        self._attempt_observer = attempt_observer

    async def generate_diagnosis(
        self,
        request: ProviderIncidentRequest,
    ) -> DiagnosisResult:
        if not isinstance(request, ProviderIncidentRequest):
            raise TypeError("request must be a ProviderIncidentRequest")
        validated_request = ProviderIncidentRequest.model_validate(
            request.model_dump(mode="python")
        )
        return await self._route(
            validated_request,
            "generate_diagnosis",
            DiagnosisResult,
        )

    async def generate_remediation(
        self,
        request: ProviderRemediationRequest,
    ) -> RemediationProposal:
        if not isinstance(request, ProviderRemediationRequest):
            raise TypeError("request must be a ProviderRemediationRequest")
        validated_request = ProviderRemediationRequest.model_validate(
            request.model_dump(mode="python")
        )
        return await self._route(
            validated_request,
            "generate_remediation",
            RemediationProposal,
        )

    def _eligible_configurations(self) -> tuple[ProviderConfig, ...]:
        enabled = tuple(
            config for config in self._configurations if config.enabled
        )
        unregistered = [
            config.provider_id.value
            for config in enabled
            if not self._registry.contains(config.provider_id)
        ]
        if unregistered:
            raise ProviderConfigurationError(
                "Enabled provider adapters are not registered: "
                + ", ".join(unregistered)
            )
        return enabled

    async def _route(
        self,
        request: _RequestT,
        method_name: str,
        response_model: type[_ResponseT],
    ) -> _ResponseT:
        configurations = self._eligible_configurations()
        attempted_provider_ids: list[str] = []

        for config in configurations:
            provider = self._registry.get(config.provider_id)
            attempted_provider_ids.append(config.provider_id.value)
            started_at = time.perf_counter()
            try:
                response = await self._invoke(
                    provider,
                    method_name,
                    request,
                    config,
                )
                validated_response = self._validate_response(
                    response,
                    response_model,
                )
            except RetryableProviderError as exc:
                self._record_attempt(
                    config,
                    len(attempted_provider_ids),
                    started_at,
                    failure_category=self._failure_category(exc),
                )
                continue
            except ProviderError as exc:
                self._record_attempt(
                    config,
                    len(attempted_provider_ids),
                    started_at,
                    failure_category=self._failure_category(exc),
                )
                raise
            except Exception:
                self._record_attempt(
                    config,
                    len(attempted_provider_ids),
                    started_at,
                    failure_category=ProviderFailureCategory.UNEXPECTED_ERROR,
                )
                raise
            else:
                self._record_attempt(
                    config,
                    len(attempted_provider_ids),
                    started_at,
                    success=True,
                )
                return validated_response

        raise ProviderFallbackExhaustedError(
            tuple(attempted_provider_ids)
        ) from None

    def _record_attempt(
        self,
        config: ProviderConfig,
        attempt_number: int,
        started_at: float,
        *,
        success: bool = False,
        failure_category: ProviderFailureCategory | None = None,
    ) -> None:
        if self._attempt_observer is None:
            return
        record = ProviderAttempt(
            provider_id=config.provider_id,
            model_id=config.model_name,
            attempt_number=attempt_number,
            success=success,
            failure_category=failure_category,
            latency_seconds=max(0.0, time.perf_counter() - started_at),
        )
        try:
            self._attempt_observer(record)
        except Exception:
            pass

    @staticmethod
    def _failure_category(
        error: ProviderError,
    ) -> ProviderFailureCategory:
        if isinstance(error, ProviderRateLimitError):
            return ProviderFailureCategory.RATE_LIMIT
        if isinstance(error, ProviderNetworkError):
            return ProviderFailureCategory.NETWORK
        if isinstance(error, ProviderServerError):
            return ProviderFailureCategory.SERVER_ERROR
        if isinstance(error, ProviderTimeoutError):
            return ProviderFailureCategory.TIMEOUT
        if isinstance(error, ProviderUnavailableError):
            return ProviderFailureCategory.UNAVAILABLE
        if isinstance(error, MalformedProviderResponseError):
            return ProviderFailureCategory.MALFORMED_RESPONSE
        if isinstance(error, ProviderAuthenticationError):
            return ProviderFailureCategory.AUTHENTICATION
        if isinstance(error, ProviderConfigurationError):
            return ProviderFailureCategory.CONFIGURATION
        if isinstance(error, ProviderClientError):
            return ProviderFailureCategory.CLIENT_ERROR
        if isinstance(error, RetryableProviderError):
            return ProviderFailureCategory.PROVIDER_ERROR
        if isinstance(error, PermanentProviderError):
            return ProviderFailureCategory.PERMANENT_PROVIDER_ERROR
        return ProviderFailureCategory.PROVIDER_ERROR

    @staticmethod
    async def _invoke(
        provider: LLMProvider,
        method_name: str,
        request: _RequestT,
        config: ProviderConfig,
    ) -> object:
        method = getattr(provider, method_name)
        try:
            return await asyncio.wait_for(
                method(request),
                timeout=config.timeout_seconds,
            )
        except TimeoutError as exc:
            raise ProviderTimeoutError(
                f"{config.provider_id.value} provider timed out"
            ) from exc
        except ConnectionError as exc:
            raise ProviderNetworkError(
                f"{config.provider_id.value} provider network request failed"
            ) from exc
        except ValidationError as exc:
            raise MalformedProviderResponseError(
                "Provider response failed schema validation"
            ) from exc

    @staticmethod
    def _validate_response(
        response: object,
        response_model: type[_ResponseT],
    ) -> _ResponseT:
        response_name = (
            "DiagnosisResult"
            if response_model is DiagnosisResult
            else "RemediationProposal"
        )
        if not isinstance(response, response_model):
            raise MalformedProviderResponseError(
                f"Provider must return a {response_name}"
            )
        try:
            return response_model.model_validate(
                response.model_dump(mode="python")
            )
        except ValidationError as exc:
            raise MalformedProviderResponseError(
                f"Provider returned an invalid {response_name}"
            ) from exc
