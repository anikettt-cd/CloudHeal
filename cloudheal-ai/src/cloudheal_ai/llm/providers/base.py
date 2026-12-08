from typing import Protocol

from cloudheal_ai.diagnosis.context import IncidentContext
from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.planning.models import RemediationProposal


class LLMProvider(Protocol):
    """Vendor-neutral interface for structured AI operations."""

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
