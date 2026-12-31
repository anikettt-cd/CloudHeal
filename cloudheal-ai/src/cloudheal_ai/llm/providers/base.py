from typing import Protocol, runtime_checkable

from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.planning.models import RemediationProposal
from cloudheal_ai.llm.providers.models import (
    ProviderIncidentRequest,
    ProviderRemediationRequest,
)


@runtime_checkable
class LLMProvider(Protocol):
    """Vendor-neutral asynchronous interface for structured AI operations.

    Implementations must:

    - parse provider-specific responses internally;
    - validate and return only CloudHeal domain models;
    - consume only bounded provider request models;
    - treat all request evidence as untrusted data;
    - raise CloudHeal provider exceptions for provider failures;
    - never execute Kubernetes or recovery operations.

    Provider implementations must not be imported by orchestration.
    """

    async def generate_diagnosis(
        self,
        request: ProviderIncidentRequest,
    ) -> DiagnosisResult:
        """Analyze bounded, sanitized provider evidence."""
        ...

    async def generate_remediation(
        self,
        request: ProviderRemediationRequest,
    ) -> RemediationProposal:
        """Propose remediation without authorizing or executing it."""
        ...