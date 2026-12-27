from cloudheal_ai.diagnosis.context import IncidentContext
from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.llm.providers.base import LLMProvider
from cloudheal_ai.orchestration.models import (
    IncidentOrchestrationResult,
    IncidentOrchestrationStatus,
)
from cloudheal_ai.planning.models import RemediationProposal
from cloudheal_ai.exceptions import (
    InvalidIncidentContextError,
    InvalidDiagnosisError,
    InvalidRemediationProposalError,
    ResourceTargetMismatchError,
)


class IncidentOrchestrator:
    """Coordinates AI diagnosis and remediation proposal generation."""

    def __init__(self, provider: LLMProvider) -> None:
        self._provider = provider

    async def run(
        self,
        context: IncidentContext,
    ) -> IncidentOrchestrationResult:
        if not isinstance(context, IncidentContext):
            raise InvalidIncidentContextError(
                "context must be an IncidentContext"
            )

        diagnosis = await self._provider.generate_diagnosis(context)

        if not isinstance(diagnosis, DiagnosisResult):
            raise InvalidDiagnosisError(
                "LLM provider must return a DiagnosisResult"
            )

        if diagnosis.confidence < 0.5:
            return IncidentOrchestrationResult(
                status=IncidentOrchestrationStatus.PLANNING_SKIPPED,
                diagnosis=diagnosis,
                reason_code="LOW_CONFIDENCE_DIAGNOSIS",
            )

        proposal = await self._provider.generate_remediation(
            context,
            diagnosis,
        )

        if not isinstance(proposal, RemediationProposal):
            raise InvalidRemediationProposalError(
                "LLM provider must return a RemediationProposal"
            )

        if proposal.target_resource_key != context.resource_key:
            raise ResourceTargetMismatchError(
                "Remediation proposal target does not match incident resource"
            )

        if proposal.action is None:
            return IncidentOrchestrationResult(
                status=IncidentOrchestrationStatus.NO_ACTION,
                diagnosis=diagnosis,
                proposal=proposal,
                reason_code="NO_ACTION_RECOMMENDED",
            )

        return IncidentOrchestrationResult(
            status=IncidentOrchestrationStatus.DIAGNOSIS_AND_PROPOSAL,
            diagnosis=diagnosis,
            proposal=proposal,
        )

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
