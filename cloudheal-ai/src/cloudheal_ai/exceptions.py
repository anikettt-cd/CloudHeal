class CloudHealAIError(Exception):
    """Base exception for CloudHeal AI advisory operations."""


class InvalidIncidentContextError(CloudHealAIError):
    """Raised when an incident context is not usable by the AI layer."""


class ProviderError(CloudHealAIError):
    """Base exception for provider-level failures."""


class RetryableProviderError(ProviderError):
    """Provider failure category that permits one fallback attempt."""


class PermanentProviderError(ProviderError):
    """Provider failure category that must not trigger fallback."""


class ProviderTimeoutError(RetryableProviderError):
    """Raised when an AI provider times out."""


class ProviderUnavailableError(RetryableProviderError):
    """Raised when an AI provider is unavailable."""


class ProviderNetworkError(RetryableProviderError):
    """Raised when a provider request fails due to a network error."""


class ProviderRateLimitError(RetryableProviderError):
    """Raised when an AI provider rate-limits a request."""


class ProviderServerError(RetryableProviderError):
    """Raised when an AI provider returns a retryable server error."""


class MalformedProviderResponseError(RetryableProviderError):
    """Raised when provider output cannot be parsed or validated."""


class ProviderAuthenticationError(PermanentProviderError):
    """Raised when provider credentials are missing or rejected."""


class ProviderConfigurationError(PermanentProviderError):
    """Raised when provider routing or configuration is invalid."""


class ProviderClientError(PermanentProviderError):
    """Raised for a permanent provider-side client error."""


class ProviderFallbackExhaustedError(ProviderUnavailableError):
    """Raised when every eligible provider failed with a retryable error."""

    def __init__(self, attempted_provider_ids: tuple[str, ...]) -> None:
        self.attempted_provider_ids = attempted_provider_ids
        if attempted_provider_ids:
            message = (
                "All eligible LLM providers failed with retryable errors"
            )
        else:
            message = "No enabled LLM providers are available"
        super().__init__(message)


class InvalidDiagnosisError(CloudHealAIError):
    """Raised when a provider returns an unusable diagnosis."""


class InvalidRemediationProposalError(CloudHealAIError):
    """Raised when a provider returns an unusable remediation proposal."""


class ResourceTargetMismatchError(InvalidRemediationProposalError):
    """Raised when a proposal targets a resource different from the incident."""
