from pydantic import ValidationError

from cloudheal_ai.diagnosis.context import IncidentContext
from cloudheal_ai.diagnosis.evidence import (
    validate_evidence_input_complexity,
)
from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.llm.providers.base import (
    LLMProvider,
    ProviderIncidentRequest,
)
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
        try:
            validate_evidence_input_complexity(context)
        except ValueError as exc:
            raise InvalidIncidentContextError(
                "incident evidence could not be safely prepared"
            ) from exc
        try:
            context = IncidentContext.model_validate(
                context.model_dump(mode="python")
            )
        except ValidationError as exc:
            raise InvalidIncidentContextError(
                "context must be a valid IncidentContext"
            ) from exc

        try:
            request = ProviderIncidentRequest.from_context(context)
        except ValueError as exc:
            raise InvalidIncidentContextError(
                "incident evidence could not be safely prepared"
            ) from exc

        diagnosis = await self._provider.generate_diagnosis(request)

        if not isinstance(diagnosis, DiagnosisResult):
            raise InvalidDiagnosisError(
                "LLM provider must return a DiagnosisResult"
            )
        try:
            diagnosis = DiagnosisResult.model_validate(
                diagnosis.model_dump(mode="python")
            )
        except ValidationError as exc:
            raise InvalidDiagnosisError(
                "LLM provider must return a valid DiagnosisResult"
            ) from exc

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
