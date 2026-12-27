from typing import Protocol, runtime_checkable

from cloudheal_ai.diagnosis.context import IncidentContext
from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.planning.models import RemediationProposal


@runtime_checkable
class LLMProvider(Protocol):
    """Vendor-neutral asynchronous interface for structured AI operations.

    Implementations must:

    - parse provider-specific responses internally;
    - validate and return only CloudHeal domain models;
    - treat incident evidence as untrusted data;
    - raise CloudHeal provider exceptions for provider failures;
    - never execute Kubernetes or recovery operations.

    Provider implementations must not be imported by orchestration.
    """

    async def generate_diagnosis(
        self,
        context: IncidentContext,
    ) -> DiagnosisResult:
        """Analyze incident evidence and return a structured diagnosis."""
        ...

    async def generate_remediation(
        self,
        context: IncidentContext,
        diagnosis: DiagnosisResult,
    ) -> RemediationProposal:
        """Propose remediation without authorizing or executing it."""
        ...