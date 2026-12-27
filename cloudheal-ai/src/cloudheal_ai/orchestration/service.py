from cloudheal_ai.diagnosis.context import IncidentContext
from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.llm.providers.base import LLMProvider
from cloudheal_ai.orchestration.models import (
    IncidentOrchestrationResult,
    IncidentOrchestrationStatus,
)
from cloudheal_ai.planning.models import RemediationProposal
from cloudheal_ai.planning.service import (
    MINIMUM_PLANNING_CONFIDENCE,
    PlanningReasonCode,
    PlanningStatus,
    RemediationPlanner,
)
from cloudheal_ai.exceptions import (
    InvalidIncidentContextError,
    InvalidDiagnosisError,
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

        if diagnosis.confidence < MINIMUM_PLANNING_CONFIDENCE:
            return IncidentOrchestrationResult(
                status=IncidentOrchestrationStatus.PLANNING_SKIPPED,
                diagnosis=diagnosis,
                reason_code=PlanningReasonCode.LOW_CONFIDENCE_DIAGNOSIS,
            )

        planning_result = await RemediationPlanner(
            self._provider
        ).plan(context, diagnosis)

        if planning_result.status == PlanningStatus.RESTART_RECOMMENDED:
            status = IncidentOrchestrationStatus.DIAGNOSIS_AND_PROPOSAL
        elif planning_result.status == PlanningStatus.NO_ACTION:
            status = IncidentOrchestrationStatus.NO_ACTION
        else:
            raise ValueError(
                "Unsupported RemediationPlanner planning status"
            )

        return IncidentOrchestrationResult(
            status=status,
            diagnosis=diagnosis,
            proposal=planning_result.proposal,
            reason_code=planning_result.reason_code,
        )

    async def analyze_incident(
        self,
        context: IncidentContext,
    ) -> IncidentOrchestrationResult:
        """Compatibility wrapper around the consolidated workflow."""
        return await self.run(context)
