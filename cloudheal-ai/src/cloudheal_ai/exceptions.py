class CloudHealAIError(Exception):
    """Base exception for CloudHeal AI advisory operations."""


class InvalidIncidentContextError(CloudHealAIError):
    """Raised when an incident context is not usable by the AI layer."""


class ProviderError(CloudHealAIError):
    """Base exception for provider-level failures."""


class ProviderTimeoutError(ProviderError):
    """Raised when an AI provider times out."""


class ProviderUnavailableError(ProviderError):
    """Raised when an AI provider is unavailable."""


class ProviderAuthenticationError(ProviderError):
    """Raised when provider credentials are missing or rejected."""


class ProviderRateLimitError(ProviderError):
    """Raised when an AI provider rate-limits a request."""


class MalformedProviderResponseError(ProviderError):
    """Raised when provider output cannot be parsed or validated."""


class InvalidDiagnosisError(CloudHealAIError):
    """Raised when a provider returns an unusable diagnosis."""


class InvalidRemediationProposalError(CloudHealAIError):
    """Raised when a provider returns an unusable remediation proposal."""


class ResourceTargetMismatchError(InvalidRemediationProposalError):
    """Raised when a proposal targets a resource different from the incident."""
