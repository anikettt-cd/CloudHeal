from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.planning.models import RemediationProposal


class IncidentOrchestrationStatus(StrEnum):
    DIAGNOSIS_AND_PROPOSAL = "DIAGNOSIS_AND_PROPOSAL"
    NO_ACTION = "NO_ACTION"
    INCONCLUSIVE = "INCONCLUSIVE"
    PLANNING_SKIPPED = "PLANNING_SKIPPED"


class IncidentOrchestrationResult(BaseModel):
    """Explicit advisory result returned by the AI orchestration workflow."""

    model_config = ConfigDict(extra="forbid")

    status: IncidentOrchestrationStatus
    diagnosis: DiagnosisResult
    proposal: RemediationProposal | None = None
    reason_code: str | None = None
