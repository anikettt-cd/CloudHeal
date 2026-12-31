from __future__ import annotations

import re
from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

from cloudheal_ai.diagnosis.context import IncidentContext
from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.exceptions import (
    InvalidIncidentContextError,
    InvalidDiagnosisError,
    InvalidRemediationProposalError,
    ResourceTargetMismatchError,
)
from cloudheal_ai.planning.models import RemediationProposal
from cloudheal_ai.diagnosis.evidence import (
    EvidenceItem,
    PreparedEvidence,
    prepare_evidence,
    validate_evidence_input_complexity,
)
from cloudheal_ai.planning.models import (
    EvidenceReference,
    RestartJustification,
)

if TYPE_CHECKING:
    from cloudheal_ai.llm.providers.base import LLMProvider

from cloudheal_ai.llm.providers.models import ProviderRemediationRequest


MINIMUM_PLANNING_CONFIDENCE = 0.5


class PlanningStatus(StrEnum):
    RESTART_RECOMMENDED = "RESTART_RECOMMENDED"
    NO_ACTION = "NO_ACTION"


class PlanningReasonCode(StrEnum):
    MISSING_TARGET_IDENTITY = "MISSING_TARGET_IDENTITY"
    INCIDENT_NOT_OPEN = "INCIDENT_NOT_OPEN"
    UNSUPPORTED_CLASSIFICATION = "UNSUPPORTED_CLASSIFICATION"
    LOW_CONFIDENCE_DIAGNOSIS = "LOW_CONFIDENCE_DIAGNOSIS"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    INCONCLUSIVE_DIAGNOSIS = "INCONCLUSIVE_DIAGNOSIS"
    PREVIOUS_RECOVERY_UNSUCCESSFUL = "PREVIOUS_RECOVERY_UNSUCCESSFUL"
    NO_ACTION_RECOMMENDED = "NO_ACTION_RECOMMENDED"
    RESTART_DEPLOYMENT_RECOMMENDED = "RESTART_DEPLOYMENT_RECOMMENDED"
    INVALID_RESTART_JUSTIFICATION = "INVALID_RESTART_JUSTIFICATION"
    INVALID_EVIDENCE_REFERENCE = "INVALID_EVIDENCE_REFERENCE"
    CONTRADICTORY_EVIDENCE = "CONTRADICTORY_EVIDENCE"
    PARTIAL_EVIDENCE = "PARTIAL_EVIDENCE"
    TRUNCATED_EVIDENCE = "TRUNCATED_EVIDENCE"


class PlanningResult(BaseModel):
    """Explicit advisory planning outcome."""

    model_config = ConfigDict(extra="forbid")

    status: PlanningStatus
    proposal: RemediationProposal | None = None
    reason_code: PlanningReasonCode

    @model_validator(mode="after")
    def validate_status_proposal_consistency(self):
        if self.status == PlanningStatus.RESTART_RECOMMENDED:
            if (
                self.proposal is None
                or self.proposal.action != "RESTART_DEPLOYMENT"
            ):
                raise ValueError(
                    "RESTART_RECOMMENDED requires a RESTART_DEPLOYMENT proposal"
                )
        if self.status == PlanningStatus.NO_ACTION:
            if (
                self.proposal is not None
                and self.proposal.action == "RESTART_DEPLOYMENT"
            ):
                raise ValueError(
                    "NO_ACTION cannot contain a RESTART_DEPLOYMENT proposal"
                )
        return self


def _valid_deployment_resource_key(resource_key: str) -> bool:
    if not isinstance(resource_key, str):
        return False
    if resource_key != resource_key.strip():
        return False
    if not resource_key:
        return False
    parts = resource_key.strip().split(":")
    if len(parts) != 4:
        return False
    if parts[0] != "kubernetes" or parts[1] != "deployment":
        return False
    namespace = parts[2]
    deployment = parts[3]
    if not namespace or not deployment:
        return False
    if namespace != namespace.strip() or deployment != deployment.strip():
        return False
    if any(character.isspace() for character in namespace + deployment):
        return False
    namespace_re = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
    deployment_re = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")
    if len(namespace) > 63 or not namespace_re.fullmatch(namespace):
        return False
    if len(deployment) > 253 or not deployment_re.fullmatch(deployment):
        return False
    return True




def _has_unsuccessful_recovery_attempt(
    context: IncidentContext,
) -> bool:
    successful_statuses = {"succeeded"}
    unresolved_statuses = {
        "failed",
        "unknown",
        "in_progress",
    }

    for attempt in context.recovery_attempts:
        normalized = attempt.status.strip().lower()
        if not normalized:
            return True
        if normalized in successful_statuses:
            continue
        if normalized in unresolved_statuses:
            return True
        return True

    return False


def _meaningful_resolved_value(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        normalized = value.strip()
        return bool(normalized) and normalized != "[REDACTED]"
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, list):
        return any(
            _meaningful_resolved_value(item)
            for item in value
        )
    if isinstance(value, dict):
        return any(
            bool(str(key).strip())
            and _meaningful_resolved_value(item)
            for key, item in value.items()
        )
    return False


def _resolve_evidence_reference(
    prepared: PreparedEvidence,
    reference: EvidenceReference,
) -> EvidenceItem | None:
    if reference.source in {
        "kubernetes.pods",
        "kubernetes.events",
    }:
        expected_source = (
            f"{reference.source}[{reference.index}]"
        )
    else:
        expected_source = reference.source

    matches = [
        item
        for item in prepared.items
        if item.source == expected_source
        and item.key == reference.key
    ]
    if len(matches) != 1:
        return None
    item = matches[0]
    if not _meaningful_resolved_value(item.value):
        return None
    return item


def _referenced_record_is_partial(
    context: IncidentContext,
    reference: EvidenceReference,
) -> bool:
    if reference.source == "kubernetes.deployment":
        deployment = context.kubernetes.deployment
        return (
            isinstance(deployment, dict)
            and deployment.get("partial") is True
        )
    if reference.source == "kubernetes.pods":
        if reference.index is None:
            return True
        if reference.index >= len(context.kubernetes.pods):
            return True
        pod = context.kubernetes.pods[reference.index]
        return (
            isinstance(pod, dict)
            and pod.get("partial") is True
        )
    if reference.source == "kubernetes.events":
        if reference.index is None:
            return True
        if reference.index >= len(context.kubernetes.events):
            return True
        event = context.kubernetes.events[reference.index]
        return (
            isinstance(event, dict)
            and event.get("partial") is True
        )
    return False


def _value_is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_replica_degradation(
    prepared: PreparedEvidence,
    references: list[EvidenceReference],
) -> tuple[bool, PlanningReasonCode]:
    allowed_keys = {
        "desired_replicas",
        "ready_replicas",
        "available_replicas",
    }
    if not references:
        return False, PlanningReasonCode.INVALID_EVIDENCE_REFERENCE

    values_by_key: dict[str, list[int]] = {
        "desired_replicas": [],
        "ready_replicas": [],
        "available_replicas": [],
    }

    for reference in references:
        if reference.key not in allowed_keys:
            return False, PlanningReasonCode.INVALID_EVIDENCE_REFERENCE
        if reference.source not in {
            "context.evidence",
            "kubernetes.deployment",
        }:
            return False, PlanningReasonCode.INVALID_EVIDENCE_REFERENCE
        if reference.index is not None:
            return False, PlanningReasonCode.INVALID_EVIDENCE_REFERENCE

        item = _resolve_evidence_reference(prepared, reference)
        if item is None:
            return False, PlanningReasonCode.INVALID_EVIDENCE_REFERENCE
        if not _value_is_int(item.value):
            return False, PlanningReasonCode.INVALID_EVIDENCE_REFERENCE
        if item.value < 0:
            return False, PlanningReasonCode.INVALID_RESTART_JUSTIFICATION
        values_by_key[reference.key].append(item.value)

    for key in allowed_keys:
        values = values_by_key[key]
        if len(set(values)) > 1:
            return False, PlanningReasonCode.CONTRADICTORY_EVIDENCE

    if not values_by_key["desired_replicas"]:
        return False, PlanningReasonCode.INVALID_EVIDENCE_REFERENCE
    if not values_by_key["ready_replicas"] and not values_by_key["available_replicas"]:
        return False, PlanningReasonCode.INVALID_EVIDENCE_REFERENCE

    desired = values_by_key["desired_replicas"][0]
    if desired <= 0:
        return False, PlanningReasonCode.INVALID_RESTART_JUSTIFICATION

    ready_values = values_by_key["ready_replicas"]
    available_values = values_by_key["available_replicas"]

    if ready_values and available_values:
        if not (
            ready_values[0] < desired
            and available_values[0] < desired
        ):
            return False, PlanningReasonCode.INVALID_RESTART_JUSTIFICATION
    elif ready_values:
        if ready_values[0] >= desired:
            return False, PlanningReasonCode.INVALID_RESTART_JUSTIFICATION
    elif available_values:
        if available_values[0] >= desired:
            return False, PlanningReasonCode.INVALID_RESTART_JUSTIFICATION
    else:
        return False, PlanningReasonCode.INVALID_RESTART_JUSTIFICATION

    return True, PlanningReasonCode.RESTART_DEPLOYMENT_RECOMMENDED


def _validate_restart_justification(
    context: IncidentContext,
    prepared: PreparedEvidence,
    proposal: RemediationProposal,
) -> tuple[bool, PlanningReasonCode]:
    if context.kubernetes.partial:
        return False, PlanningReasonCode.PARTIAL_EVIDENCE
    if context.kubernetes.errors:
        return False, PlanningReasonCode.PARTIAL_EVIDENCE

    if prepared.truncation.count_exceeded:
        return False, PlanningReasonCode.TRUNCATED_EVIDENCE
    if prepared.truncation.size_exceeded:
        return False, PlanningReasonCode.TRUNCATED_EVIDENCE
    if prepared.contradictions:
        return False, PlanningReasonCode.CONTRADICTORY_EVIDENCE

    if proposal.restart_justification is None:
        return False, PlanningReasonCode.INVALID_RESTART_JUSTIFICATION
    if not proposal.evidence_references:
        return False, PlanningReasonCode.INVALID_EVIDENCE_REFERENCE

    for reference in proposal.evidence_references:
        if _referenced_record_is_partial(context, reference):
            return False, PlanningReasonCode.PARTIAL_EVIDENCE

    if (
        proposal.restart_justification
        == RestartJustification.REPLICA_DEGRADATION
    ):
        return _validate_replica_degradation(
            prepared,
            proposal.evidence_references,
        )
    if proposal.restart_justification == RestartJustification.CRASH_LOOP:
        return False, PlanningReasonCode.INVALID_RESTART_JUSTIFICATION
    return False, PlanningReasonCode.INVALID_RESTART_JUSTIFICATION


def _no_action_proposal(
    context: IncidentContext,
    diagnosis: DiagnosisResult,
    rationale: str,
    reason_code: PlanningReasonCode,
    confidence: float,
) -> PlanningResult:
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action=None,
        rationale=rationale,
        confidence=min(confidence, diagnosis.confidence),
        expected_outcome="Collect additional evidence or retain Kubernetes control.",
        safety_considerations=[
            "No infrastructure action is authorized.",
            "Human review is required before further recovery.",
        ],
    )
    return PlanningResult(
        status=PlanningStatus.NO_ACTION,
        proposal=proposal,
        reason_code=reason_code,
    )


class RemediationPlanner:
    """Produce an evidence-aware, advisory remediation recommendation."""

    def __init__(self, provider: LLMProvider) -> None:
        self._provider = provider

    async def plan(
        self,
        context: IncidentContext,
        diagnosis: DiagnosisResult,
    ) -> PlanningResult:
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
        if not isinstance(diagnosis, DiagnosisResult):
            raise InvalidDiagnosisError(
                "diagnosis must be a DiagnosisResult"
            )
        try:
            diagnosis = DiagnosisResult.model_validate(
                diagnosis.model_dump(mode="python")
            )
        except ValidationError as exc:
            raise InvalidDiagnosisError(
                "diagnosis must be a valid DiagnosisResult"
            ) from exc
        if not _valid_deployment_resource_key(context.resource_key):
            return PlanningResult(
                status=PlanningStatus.NO_ACTION,
                proposal=None,
                reason_code=PlanningReasonCode.MISSING_TARGET_IDENTITY,
            )
        if context.status != "OPEN":
            return _no_action_proposal(
                context,
                diagnosis,
                "Recovery planning requires an open incident.",
                PlanningReasonCode.INCIDENT_NOT_OPEN,
                diagnosis.confidence,
            )
        if context.classification != "DEPLOYMENT_DEGRADED":
            return _no_action_proposal(
                context,
                diagnosis,
                "The incident classification does not support Deployment restart.",
                PlanningReasonCode.UNSUPPORTED_CLASSIFICATION,
                diagnosis.confidence,
            )
        if diagnosis.confidence < MINIMUM_PLANNING_CONFIDENCE:
            return _no_action_proposal(
                context,
                diagnosis,
                "Diagnosis confidence is too low to justify remediation.",
                PlanningReasonCode.LOW_CONFIDENCE_DIAGNOSIS,
                diagnosis.confidence,
            )
        if _has_unsuccessful_recovery_attempt(context):
            return _no_action_proposal(
                context,
                diagnosis,
                "A previous or unresolved recovery attempt makes another restart unsafe.",
                PlanningReasonCode.PREVIOUS_RECOVERY_UNSUCCESSFUL,
                diagnosis.confidence,
            )

        try:
            prepared = prepare_evidence(context)
        except ValueError as exc:
            raise InvalidIncidentContextError(
                "incident evidence could not be safely prepared"
            ) from exc
        provider_request = ProviderRemediationRequest.from_context(
            context,
            diagnosis,
            prepared,
        )

        proposal = await self._provider.generate_remediation(provider_request)

        if not isinstance(proposal, RemediationProposal):
            raise InvalidRemediationProposalError(
                "LLM provider must return a RemediationProposal"
            )
        try:
            proposal = RemediationProposal.model_validate(
                proposal.model_dump(mode="python")
            )
        except ValidationError as exc:
            raise InvalidRemediationProposalError(
                "LLM provider must return a valid RemediationProposal"
            ) from exc
        if proposal.target_resource_key != context.resource_key:
            raise ResourceTargetMismatchError(
                "Remediation proposal target does not match incident resource"
            )
        if proposal.action not in {None, "RESTART_DEPLOYMENT"}:
            raise InvalidRemediationProposalError(
                "Remediation proposal contains an unsupported action"
            )
        if proposal.requires_human_review is not True:
            raise InvalidRemediationProposalError(
                "Remediation proposals must require human review"
            )
        if proposal.confidence > diagnosis.confidence:
            raise InvalidRemediationProposalError(
                "Remediation confidence cannot exceed diagnosis confidence"
            )

        if proposal.action is None:
            return PlanningResult(
                status=PlanningStatus.NO_ACTION,
                proposal=proposal,
                reason_code=PlanningReasonCode.NO_ACTION_RECOMMENDED,
            )

        if not proposal.safety_considerations:
            raise InvalidRemediationProposalError(
                "Restart proposals must include safety considerations"
            )

        justified, reason_code = _validate_restart_justification(
            context,
            prepared,
            proposal,
        )
        if not justified:
            return _no_action_proposal(
                context,
                diagnosis,
                "A restart recommendation could not be validated from structured evidence.",
                reason_code,
                min(proposal.confidence, diagnosis.confidence),
            )

        return PlanningResult(
            status=PlanningStatus.RESTART_RECOMMENDED,
            proposal=proposal,
            reason_code=PlanningReasonCode.RESTART_DEPLOYMENT_RECOMMENDED,
        )
