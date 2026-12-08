from cloudheal_ai.diagnosis.context import IncidentContext
from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.llm.providers.base import LLMProvider
from cloudheal_ai.planning.models import RemediationProposal


class IncidentOrchestrator:
    """Coordinates AI diagnosis and remediation proposal generation."""

    def __init__(self, provider: LLMProvider) -> None:
        self._provider = provider

    async def analyze_incident(
        self,
        context: IncidentContext,
    ) -> tuple[DiagnosisResult, RemediationProposal]:
        diagnosis = await self._provider.generate_diagnosis(context)

        if not isinstance(diagnosis, DiagnosisResult):
            raise TypeError(
                "LLM provider must return a DiagnosisResult"
            )

        proposal = await self._provider.generate_remediation(
            context,
            diagnosis,
        )

        if not isinstance(proposal, RemediationProposal):
            raise TypeError(
                "LLM provider must return a RemediationProposal"
            )

        if proposal.target_resource_key != context.resource_key:
            raise ValueError(
                "Remediation proposal target does not match incident resource"
            )

        return diagnosis, proposal
