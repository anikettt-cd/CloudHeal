from enum import StrEnum

from pydantic import BaseModel, ConfigDict, model_validator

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

    @staticmethod
    def _reason_code_value(reason_code: object) -> str | None:
        if reason_code is None:
            return None
        value = getattr(reason_code, "value", reason_code)
        return str(value)

    @model_validator(mode="after")
    def validate_status_proposal_consistency(self):
        reason_code = self._reason_code_value(self.reason_code)

        if self.status == IncidentOrchestrationStatus.DIAGNOSIS_AND_PROPOSAL:
            if (
                self.proposal is None
                or self.proposal.action != "RESTART_DEPLOYMENT"
            ):
                raise ValueError(
                    "DIAGNOSIS_AND_PROPOSAL requires a restart proposal"
                )
            if reason_code != "RESTART_DEPLOYMENT_RECOMMENDED":
                raise ValueError(
                    "DIAGNOSIS_AND_PROPOSAL requires "
                    "RESTART_DEPLOYMENT_RECOMMENDED"
                )

        if self.status == IncidentOrchestrationStatus.NO_ACTION:
            if (
                self.proposal is not None
                and self.proposal.action == "RESTART_DEPLOYMENT"
            ):
                raise ValueError(
                    "NO_ACTION cannot contain a restart proposal"
                )
            if reason_code not in {
                "MISSING_TARGET_IDENTITY",
                "INCIDENT_NOT_OPEN",
                "UNSUPPORTED_CLASSIFICATION",
                "LOW_CONFIDENCE_DIAGNOSIS",
                "INSUFFICIENT_EVIDENCE",
                "INCONCLUSIVE_DIAGNOSIS",
                "PREVIOUS_RECOVERY_UNSUCCESSFUL",
                "INVALID_RESTART_JUSTIFICATION",
                "INVALID_EVIDENCE_REFERENCE",
                "CONTRADICTORY_EVIDENCE",
                "PARTIAL_EVIDENCE",
                "TRUNCATED_EVIDENCE",
                "NO_ACTION_RECOMMENDED",
            }:
                raise ValueError(
                    "NO_ACTION requires an appropriate planning reason code"
                )

        if self.status == IncidentOrchestrationStatus.PLANNING_SKIPPED:
            if self.proposal is not None:
                raise ValueError(
                    "PLANNING_SKIPPED cannot contain a proposal"
                )
            if reason_code not in {
                "LOW_CONFIDENCE_DIAGNOSIS",
            }:
                raise ValueError(
                    "PLANNING_SKIPPED requires LOW_CONFIDENCE_DIAGNOSIS"
                )

        if self.status == IncidentOrchestrationStatus.INCONCLUSIVE:
            if self.proposal is not None:
                raise ValueError(
                    "INCONCLUSIVE cannot contain a proposal"
                )
            if reason_code not in {
                "INCONCLUSIVE_DIAGNOSIS",
            }:
                raise ValueError(
                    "INCONCLUSIVE requires INCONCLUSIVE_DIAGNOSIS"
                )

        return self
