import asyncio

import pytest

from cloudheal_ai.diagnosis.context import (
    IncidentContext,
    KubernetesEvidence,
    RecoveryAttemptContext,
)
from cloudheal_ai.diagnosis.models import DiagnosisResult
from cloudheal_ai.llm.providers.base import (
    ProviderIncidentRequest,
    ProviderRemediationRequest,
)
from cloudheal_ai.exceptions import (
    InvalidRemediationProposalError,
    ProviderUnavailableError,
    ResourceTargetMismatchError,
)
from cloudheal_ai.planning.service import (
    PlanningReasonCode,
    PlanningResult,
    PlanningStatus,
    RemediationPlanner,
)
from cloudheal_ai.planning.models import RemediationProposal
from cloudheal_ai.planning.models import EvidenceReference, RestartJustification


RESOURCE_KEY = "kubernetes:deployment:default:api"


def make_context(**updates):
    values = {
        "incident_id": 42,
        "resource_key": RESOURCE_KEY,
        "status": "OPEN",
        "classification": "DEPLOYMENT_DEGRADED",
        "evidence": {"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
        "kubernetes": KubernetesEvidence(
            deployment={
                "desired_replicas": 3,
                "ready_replicas": 1,
                "available_replicas": 1,
            },
        ),
    }
    values.update(updates)
    return IncidentContext(**values)


def make_diagnosis(**updates):
    values = {
        "summary": "Deployment replicas are unavailable.",
        "suspected_root_cause": "One or more pods are not ready.",
        "confidence": 0.85,
        "supporting_evidence": ["ready_replicas=1, desired_replicas=3"],
        "missing_information": [],
        "requires_human_review": True,
    }
    values.update(updates)
    return DiagnosisResult(**values)


class MockProvider:
    def __init__(self, proposal=None, error=None):
        self.proposal = proposal
        self.error = error
        self.calls = 0

    async def generate_diagnosis(self, request: ProviderIncidentRequest):
        raise AssertionError("planning test should not generate diagnosis")

    async def generate_remediation(self, request: ProviderRemediationRequest):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.proposal


def restart_proposal(context, confidence=0.75):
    return RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="The deployment is degraded because pods are not ready.",
        confidence=confidence,
        expected_outcome="The deployment may regain ready replicas.",
        safety_considerations=[
            "Verify capacity and preserve existing Kubernetes scheduling.",
        ],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.deployment",
                key="desired_replicas",
            ),
            EvidenceReference(
                source="kubernetes.deployment",
                key="ready_replicas",
            ),
        ],
    )


def test_valid_restart_proposal():
    context = make_context()
    provider = MockProvider(restart_proposal(context))

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.RESTART_RECOMMENDED
    assert result.proposal is not None
    assert result.proposal.action == "RESTART_DEPLOYMENT"
    assert provider.calls == 1


@pytest.mark.parametrize(
    ("status", "proposal"),
    [
        (
            PlanningStatus.RESTART_RECOMMENDED,
            None,
        ),
        (
            PlanningStatus.NO_ACTION,
            RemediationProposal(
                target_resource_key=RESOURCE_KEY,
                action="RESTART_DEPLOYMENT",
                rationale="Deployment restart",
                confidence=0.5,
                expected_outcome="Replicas recover",
                safety_considerations=["Review first"],
                restart_justification=RestartJustification.REPLICA_DEGRADATION,
                evidence_references=[
                    EvidenceReference(
                        source="kubernetes.deployment",
                        key="desired_replicas",
                    ),
                ],
            ),
        ),
    ],
)
def test_planning_result_rejects_status_proposal_contradictions(
    status,
    proposal,
):
    with pytest.raises(ValueError):
        PlanningResult(
            status=status,
            proposal=proposal,
            reason_code=PlanningReasonCode.NO_ACTION_RECOMMENDED,
        )


def test_valid_no_action_result():
    context = make_context()
    provider = MockProvider(
        RemediationProposal(
            target_resource_key=context.resource_key,
            action=None,
            rationale="Additional evidence is required.",
            confidence=0.4,
            expected_outcome="Do not change the deployment.",
            safety_considerations=["No infrastructure action is authorized."],
        )
    )

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.proposal is not None
    assert result.proposal.action is None
    assert result.reason_code == "NO_ACTION_RECOMMENDED"


@pytest.mark.parametrize("confidence", [0.0, 0.49])
def test_low_confidence_returns_no_action_without_provider(confidence):
    context = make_context()
    provider = MockProvider()

    result = asyncio.run(
        RemediationPlanner(provider).plan(
            context,
            make_diagnosis(confidence=confidence),
        )
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "LOW_CONFIDENCE_DIAGNOSIS"
    assert provider.calls == 0


def test_insufficient_evidence_returns_no_action():
    context = make_context()
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica state is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.deployment",
                key="not_a_real_field",
            )
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(
            context,
            make_diagnosis(
                supporting_evidence=[],
                missing_information=["Pod logs"],
            ),
        )
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "INVALID_EVIDENCE_REFERENCE"
    assert provider.calls == 1


def test_diagnosis_only_evidence_is_not_sufficient():
    context = make_context(
        evidence={},
        kubernetes=KubernetesEvidence(),
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica state is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.deployment",
                key="not_a_real_field",
            )
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(
            context,
            make_diagnosis(
                supporting_evidence=["The Deployment is unavailable"],
            ),
        )
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "INVALID_EVIDENCE_REFERENCE"
    assert provider.calls == 1


@pytest.mark.parametrize(
    "evidence",
    [
        {},
        {"note": "deployment"},
        {"note": ""},
        {"unrelated": {"nested": "value"}},
        {"ready_replicas": None},
        {"desired_replicas": ""},
    ],
)
def test_empty_or_irrelevant_context_evidence_is_insufficient(evidence):
    context = make_context(
        evidence=evidence,
        kubernetes=KubernetesEvidence(),
    )
    provider = MockProvider(restart_proposal(context))

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "INVALID_EVIDENCE_REFERENCE"
    assert provider.calls == 1


def test_context_evidence_supports_valid_restart():
    context = make_context(
        evidence={"ready_replicas": 1, "desired_replicas": 3},
        kubernetes=KubernetesEvidence(),
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica state is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="context.evidence",
                key="desired_replicas",
            ),
            EvidenceReference(
                source="context.evidence",
                key="ready_replicas",
            ),
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.RESTART_RECOMMENDED


def test_normal_multiple_pods_do_not_block_replica_restart():
    context = make_context(
        evidence={"ready_replicas": 1, "desired_replicas": 3},
        kubernetes=KubernetesEvidence(
            pods=[
                {"name": "api-a", "phase": "Running", "ready": True},
                {"name": "api-b", "phase": "Running", "ready": False},
            ],
        ),
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica state is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="context.evidence",
                key="desired_replicas",
            ),
            EvidenceReference(
                source="context.evidence",
                key="ready_replicas",
            ),
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.RESTART_RECOMMENDED


def test_diagnosis_supporting_evidence_empty_but_structured_evidence_can_restart():
    context = make_context(
        evidence={"ready_replicas": 1, "desired_replicas": 3},
        kubernetes=KubernetesEvidence(),
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica state is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="context.evidence",
                key="desired_replicas",
            ),
            EvidenceReference(
                source="context.evidence",
                key="ready_replicas",
            ),
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(
            context,
            make_diagnosis(supporting_evidence=[]),
        )
    )

    assert result.status == PlanningStatus.RESTART_RECOMMENDED


def test_restart_without_resolvable_structured_evidence_returns_no_action():
    context = make_context()
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica state is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.deployment",
                key="not_a_real_field",
            )
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION


def test_partial_evidence_collection_blocks_restart():
    context = make_context(
        evidence={"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
        kubernetes=KubernetesEvidence(
            partial=True,
            errors={"pods": "timeout"},
        ),
    )
    provider = MockProvider(restart_proposal(context))

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "PARTIAL_EVIDENCE"
    assert provider.calls == 1


def test_unknown_word_in_valid_diagnosis_does_not_reject_restart():
    context = make_context()
    provider = MockProvider(restart_proposal(context))

    result = asyncio.run(
        RemediationPlanner(provider).plan(
            context,
            make_diagnosis(
                suspected_root_cause="Root cause is unknown.",
                confidence=0.85,
            ),
        )
    )

    assert result.status == PlanningStatus.RESTART_RECOMMENDED
    assert provider.calls == 1


def test_missing_target_identity_returns_no_action_without_proposal():
    context = make_context(resource_key="")
    provider = MockProvider()

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.proposal is None
    assert result.reason_code == "MISSING_TARGET_IDENTITY"
    assert provider.calls == 0


@pytest.mark.parametrize(
    "resource_key",
    [
        " kubernetes:deployment:default:api",
        "kubernetes:deployment:default:api ",
        "kubernetes:deployment: :api",
        "kubernetes:deployment:default: ",
        "kubernetes:deployment::api",
        "kubernetes:deployment:default:",
        "kubernetes:deployment:Default:api",
    ],
)
def test_invalid_resource_key_components_return_no_action(resource_key):
    context = make_context(resource_key=resource_key)
    provider = MockProvider(restart_proposal(context))

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "MISSING_TARGET_IDENTITY"
    assert provider.calls == 0


@pytest.mark.parametrize(
    "resource_key",
    [
        "kubernetes:deployment:default:api",
        "kubernetes:deployment:prod-east:video-api",
    ],
)
def test_valid_resource_key_components_are_accepted(resource_key):
    context = make_context(resource_key=resource_key)
    provider = MockProvider(restart_proposal(context))

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.RESTART_RECOMMENDED


def test_incorrect_target_identity_is_rejected():
    context = make_context()
    proposal = restart_proposal(context)
    proposal = RemediationProposal(
        target_resource_key="kubernetes:deployment:default:other",
        action=proposal.action,
        rationale=proposal.rationale,
        confidence=proposal.confidence,
        expected_outcome=proposal.expected_outcome,
        safety_considerations=proposal.safety_considerations,
        restart_justification=proposal.restart_justification,
        evidence_references=proposal.evidence_references,
    )
    provider = MockProvider(proposal)

    with pytest.raises(ResourceTargetMismatchError):
        asyncio.run(
            RemediationPlanner(provider).plan(context, make_diagnosis())
        )


def test_unsupported_action_provider_output_is_rejected():
    context = make_context()

    class UnsupportedProvider(MockProvider):
        async def generate_remediation(self, request: ProviderRemediationRequest):
            self.calls += 1
            return {"action": "DELETE_DEPLOYMENT"}

    with pytest.raises(InvalidRemediationProposalError):
        asyncio.run(
            RemediationPlanner(UnsupportedProvider()).plan(
                context,
                make_diagnosis(),
            )
        )


@pytest.mark.parametrize("status", ["FAILED", "UNKNOWN", "IN_PROGRESS"])
def test_previous_unsuccessful_attempt_returns_no_action(status):
    context = make_context(
        recovery_attempts=[
            RecoveryAttemptContext(
                attempt_id="7",
                action="RESTART_DEPLOYMENT",
                status=status,
                reason_code="DEPLOYMENT_STILL_DEGRADED",
            )
        ]
    )
    provider = MockProvider()

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "PREVIOUS_RECOVERY_UNSUCCESSFUL"
    assert provider.calls == 0


@pytest.mark.parametrize(
    "status",
    [" failed ", " FaIlEd ", " unknown ", " in_progress ", "", "NOT_A_STATUS"],
)
def test_unrecognized_or_unresolved_statuses_block_restart(status):
    context = make_context(
        recovery_attempts=[
            RecoveryAttemptContext(
                attempt_id="8",
                action="RESTART_DEPLOYMENT",
                status=status,
            )
        ]
    )
    provider = MockProvider(restart_proposal(context))

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "PREVIOUS_RECOVERY_UNSUCCESSFUL"
    assert provider.calls == 0


def test_explicit_succeeded_status_does_not_block_restart():
    context = make_context(
        recovery_attempts=[
            RecoveryAttemptContext(
                attempt_id="9",
                action="RESTART_DEPLOYMENT",
                status="  SuCcEeDeD  ",
            )
        ]
    )
    provider = MockProvider(restart_proposal(context))

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.RESTART_RECOMMENDED
    assert provider.calls == 1


def test_human_review_is_enforced():
    context = make_context()

    class DisablingProvider(MockProvider):
        async def generate_remediation(self, request: ProviderRemediationRequest):
            self.calls += 1
            return {
                "target_resource_key": request.target_resource_key,
                "action": "RESTART_DEPLOYMENT",
                "rationale": "Restart may restore replicas.",
                "confidence": 0.7,
                "expected_outcome": "Replicas recover.",
                "safety_considerations": ["Review capacity."],
                "requires_human_review": False,
            }

    with pytest.raises(InvalidRemediationProposalError):
        asyncio.run(
            RemediationPlanner(DisablingProvider()).plan(
                context,
                make_diagnosis(),
            )
        )


def test_malformed_provider_output_is_rejected():
    context = make_context()
    provider = MockProvider({"action": "RESTART_DEPLOYMENT"})

    with pytest.raises(InvalidRemediationProposalError):
        asyncio.run(
            RemediationPlanner(provider).plan(context, make_diagnosis())
        )


def test_provider_error_propagates():
    context = make_context()
    provider = MockProvider(
        error=ProviderUnavailableError("provider unavailable")
    )

    with pytest.raises(ProviderUnavailableError):
        asyncio.run(
            RemediationPlanner(provider).plan(context, make_diagnosis())
        )


def test_restart_requires_safety_considerations():
    context = make_context()

    provider = MockProvider(
        RemediationProposal(
            target_resource_key=context.resource_key,
            action="RESTART_DEPLOYMENT",
            rationale="Restart may restore replicas.",
            confidence=0.7,
            expected_outcome="Replicas recover.",
            safety_considerations=[],
            restart_justification=RestartJustification.REPLICA_DEGRADATION,
            evidence_references=[
                EvidenceReference(
                    source="kubernetes.deployment",
                    key="desired_replicas",
                ),
                EvidenceReference(
                    source="kubernetes.deployment",
                    key="ready_replicas",
                ),
            ],
        )
    )

    with pytest.raises(
        InvalidRemediationProposalError,
        match="safety considerations",
    ):
        asyncio.run(
            RemediationPlanner(provider).plan(
                context,
                make_diagnosis(),
            )
        )


def test_proposal_confidence_cannot_exceed_diagnosis_confidence():
    context = make_context()
    provider = MockProvider(restart_proposal(context, confidence=0.95))

    with pytest.raises(
        InvalidRemediationProposalError,
        match="cannot exceed diagnosis confidence",
    ):
        asyncio.run(
            RemediationPlanner(provider).plan(
                context,
                make_diagnosis(confidence=0.85),
            )
        )


def test_free_text_rationale_does_not_override_structured_evidence():
    context = make_context()
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="A database migration will restore cache consistency.",
        confidence=0.75,
        expected_outcome="The application cache becomes consistent.",
        safety_considerations=["Review capacity and human approval."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.deployment",
                key="desired_replicas",
            ),
            EvidenceReference(
                source="kubernetes.deployment",
                key="ready_replicas",
            ),
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.RESTART_RECOMMENDED
    assert result.proposal is not None
    assert result.proposal.action == "RESTART_DEPLOYMENT"


@pytest.mark.parametrize(
    "involved_object",
    [
        None,
        {},
        {"kind": "Pod", "namespace": "default"},
        {"kind": "Pod", "name": "api-0"},
        {"kind": "Deployment", "name": "api", "namespace": "default"},
        {"kind": "Pod", "name": "api-0", "namespace": "other"},
    ],
)
def test_crash_loop_event_identity_must_be_complete_and_valid(
    involved_object,
):
    event = {
        "reason": "CrashLoopBackOff",
        "message": "Container is restarting",
    }
    if involved_object is not None:
        event["involved_object"] = involved_object

    context = make_context(
        kubernetes=KubernetesEvidence(
            deployment={
                "name": "api",
                "namespace": "default",
                "selector": {"matchLabels": {"app": "api"}},
            },
            pods=[
                {
                    "name": "api-0",
                    "namespace": "default",
                    "labels": {"app": "api"},
                    "owner_references": [
                        {"kind": "ReplicaSet", "name": "api-rs"}
                    ],
                }
            ],
            events=[event],
        )
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="The container has an explicit crash-loop event.",
        confidence=0.8,
        expected_outcome="The pod recovers.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.CRASH_LOOP,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.events",
                index=0,
                key="reason",
            )
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION


@pytest.mark.parametrize(
    "pod",
    [
        {"name": "api-0", "namespace": "default"},
        {
            "name": "api-0",
            "namespace": "default",
            "labels": {"app": "other"},
            "owner_references": [
                {"kind": "ReplicaSet", "name": "other-rs"}
            ],
        },
        {
            "name": "api-0",
            "namespace": "default",
            "labels": {"app": "api"},
            "owner_references": [
                {"kind": "ReplicaSet", "name": "api-rs-1"},
                {"kind": "ReplicaSet", "name": "api-rs-2"},
            ],
        },
    ],
)
def test_crash_loop_pod_owner_must_be_unambiguous(pod):
    context = make_context(
        kubernetes=KubernetesEvidence(
            deployment={
                "name": "api",
                "namespace": "default",
                "selector": {"matchLabels": {"app": "api"}},
            },
            pods=[pod],
            events=[
                {
                    "reason": "CrashLoopBackOff",
                    "message": "Container is restarting",
                    "involved_object": {
                        "kind": "Pod",
                        "name": "api-0",
                        "namespace": "default",
                        "uid": "pod-api-0",
                    },
                }
            ],
        )
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="The container has an explicit crash-loop event.",
        confidence=0.8,
        expected_outcome="The pod recovers.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.CRASH_LOOP,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.events",
                index=0,
                key="reason",
            )
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION


def test_crash_loop_event_message_cannot_substitute_for_reason():
    context = make_context(
        kubernetes=KubernetesEvidence(
            deployment={
                "name": "api",
                "namespace": "default",
                "selector": {"matchLabels": {"app": "api"}},
            },
            pods=[
                {
                    "name": "api-0",
                    "namespace": "default",
                    "labels": {"app": "api"},
                    "owner_references": [
                        {"kind": "Deployment", "name": "api"}
                    ],
                }
            ],
            events=[
                {
                    "reason": "BackOff",
                    "message": "CrashLoopBackOff",
                    "involved_object": {
                        "kind": "Pod",
                        "name": "api-0",
                        "namespace": "default",
                    },
                }
            ],
        )
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="The container is crashing.",
        confidence=0.8,
        expected_outcome="The pod recovers.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.CRASH_LOOP,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.events",
                index=0,
                key="reason",
            )
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION


def test_unrelated_restart_shares_no_deterministic_consistency_requirement():
    context = make_context(
        evidence={"note": "deployment"},
        kubernetes=KubernetesEvidence(),
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Restart the deployment for deployment cache consistency.",
        confidence=0.75,
        expected_outcome="The deployment cache becomes consistent.",
        safety_considerations=["Review the deployment before action."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.deployment",
                key="desired_replicas",
            ),
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.proposal is not None
    assert result.proposal.action is None


def test_partial_deployment_record_blocks_restart():
    context = make_context(
        evidence={"desired_replicas": 3, "ready_replicas": 1},
        kubernetes=KubernetesEvidence(
            deployment={
                "desired_replicas": 3,
                "ready_replicas": 1,
                "available_replicas": 1,
                "partial": True,
            },
        ),
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica state is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.deployment",
                key="desired_replicas",
            ),
            EvidenceReference(
                source="kubernetes.deployment",
                key="ready_replicas",
            ),
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "PARTIAL_EVIDENCE"


def test_complete_deployment_record_supports_restart():
    context = make_context(
        kubernetes=KubernetesEvidence(
            deployment={
                "desired_replicas": 3,
                "ready_replicas": 1,
                "available_replicas": 1,
                "partial": False,
            },
        ),
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica state is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.deployment",
                key="desired_replicas",
            ),
            EvidenceReference(
                source="kubernetes.deployment",
                key="ready_replicas",
            ),
            EvidenceReference(
                source="kubernetes.deployment",
                key="available_replicas",
            ),
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.RESTART_RECOMMENDED


def test_partial_crash_loop_event_blocks_restart():
    context = make_context(
        kubernetes=KubernetesEvidence(
            events=[
                {
                    "reason": "CrashLoopBackOff",
                    "message": "Container is restarting",
                    "partial": True,
                }
            ],
        )
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="The container has an explicit crash-loop event.",
        confidence=0.8,
        expected_outcome="The pod recovers.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.CRASH_LOOP,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.events",
                index=0,
                key="reason",
            )
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "PARTIAL_EVIDENCE"


def test_crash_loop_evidence_without_proven_owner_chain_fails_closed():
    context = make_context(
        evidence={"crash_loop_detected": True},
        kubernetes=KubernetesEvidence(
            deployment={
                "desired_replicas": 1,
                "ready_replicas": 0,
                "available_replicas": 0,
                "name": "api",
                "namespace": "default",
                "selector": {
                    "match_labels": {"app": "api"}
                },
            },
            pods=[
                {
                    "name": "api-0",
                    "namespace": "default",
                    "phase": "Running",
                    "ready": False,
                    "labels": {"app": "api"},
                    "owner_references": [
                        {
                            "kind": "ReplicaSet",
                            "name": "foreign-api-abc",
                        }
                    ],
                    "containers": [
                        {
                            "name": "api",
                            "ready": False,
                            "restart_count": 7,
                            "state": "waiting",
                            "reason": "CrashLoopBackOff",
                        }
                    ],
                }
            ],
            events=[
                {
                    "reason": "CrashLoopBackOff",
                    "message": "Container is restarting",
                    "involved_object": {
                        "kind": "Pod",
                        "name": "api-0",
                        "namespace": "default",
                        "uid": "pod-api-0",
                    },
                }
            ],
        ),
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="The container has an explicit crash-loop event.",
        confidence=0.8,
        expected_outcome="The container may return to a healthy state.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.CRASH_LOOP,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.events",
                index=0,
                key="reason",
            )
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert (
        result.reason_code
        == PlanningReasonCode.INVALID_RESTART_JUSTIFICATION
    )
    assert result.proposal is not None
    assert result.proposal.action is None
    assert result.proposal.restart_justification is None
    assert result.proposal.evidence_references == []


@pytest.mark.parametrize(
    ("source", "index", "key"),
    [
        ("kubernetes.pods", 0, "name"),
        ("kubernetes.pods", 0, "annotations.owner"),
        ("kubernetes.pods", 0, "phase"),
        ("kubernetes.events", 0, "message"),
    ],
)
def test_non_reason_crash_loop_evidence_is_rejected(
    source,
    index,
    key,
):
    context = make_context(
        kubernetes=KubernetesEvidence(
            pods=[
                {
                    "name": "CrashLoopBackOff",
                    "phase": "CrashLoopBackOff",
                    "annotations": {"owner": "CrashLoopBackOff"},
                }
            ],
            events=[
                {
                    "reason": "BackOff",
                    "message": "CrashLoopBackOff",
                }
            ],
        )
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="The pod is in a crash loop.",
        confidence=0.8,
        expected_outcome="The pod recovers.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.CRASH_LOOP,
        evidence_references=[
            EvidenceReference(
                source=source,
                index=index,
                key=key,
            )
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code in {
        "INVALID_RESTART_JUSTIFICATION",
        "INVALID_EVIDENCE_REFERENCE",
    }


def test_truncated_evidence_returns_no_action():
    evidence = {
        f"field_{index}": "x" * 100
        for index in range(400)
    }
    evidence.update({
        "desired_replicas": 3,
        "ready_replicas": 1,
        "available_replicas": 1,
    })
    context = make_context(evidence=evidence)
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica state is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.deployment",
                key="desired_replicas",
            ),
            EvidenceReference(
                source="kubernetes.deployment",
                key="ready_replicas",
            ),
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "TRUNCATED_EVIDENCE"


def test_missing_crash_loop_event_returns_no_action():
    context = make_context(
        kubernetes=KubernetesEvidence(
            pods=[
                {
                    "name": "api-0",
                    "phase": "Running",
                    "ready": False,
                    "containers": [
                        {"restart_count": 7, "ready": False}
                    ],
                }
            ],
            events=[],
        )
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="A restart count indicates a crash loop.",
        confidence=0.8,
        expected_outcome="The pod recovers.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.CRASH_LOOP,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.pods",
                index=0,
                key="containers",
            )
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION


def test_invalid_evidence_key_returns_no_action():
    context = make_context()
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica state is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="kubernetes.deployment",
                key="not_a_real_key",
            )
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "INVALID_EVIDENCE_REFERENCE"


def test_redacted_evidence_reference_returns_no_action():
    context = make_context(
        evidence={"api_key": "Bearer abcdefghijklmnopqrstuvwxyz012345"},
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica state is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="context.evidence",
                key="api_key",
            ),
            EvidenceReference(
                source="kubernetes.deployment",
                key="desired_replicas",
            ),
            EvidenceReference(
                source="kubernetes.deployment",
                key="ready_replicas",
            ),
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION


def test_contradictory_replica_evidence_returns_no_action():
    context = make_context(
        evidence={"desired_replicas": 3, "ready_replicas": 1},
        kubernetes=KubernetesEvidence(
            deployment={
                "desired_replicas": 3,
                "ready_replicas": 2,
                "available_replicas": 2,
            },
        ),
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica state is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="context.evidence",
                key="desired_replicas",
            ),
            EvidenceReference(
                source="context.evidence",
                key="ready_replicas",
            ),
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "CONTRADICTORY_EVIDENCE"


@pytest.mark.parametrize(
    "evidence_references",
    [
        [
            EvidenceReference(
                source="kubernetes.events",
                index=0,
                key="reason",
            ),
            EvidenceReference(
                source="kubernetes.events",
                index=0,
                key="message",
            ),
        ],
        [
            EvidenceReference(
                source="kubernetes.events",
                index=0,
                key="reason",
            ),
            EvidenceReference(
                source="kubernetes.pods",
                index=0,
                key="phase",
            ),
        ],
    ],
)
def test_crash_loop_references_must_be_exactly_one_event_reason(
    evidence_references,
):
    context = make_context(
        kubernetes=KubernetesEvidence(
            pods=[{"name": "api-0", "phase": "Running"}],
            events=[
                {
                    "reason": "CrashLoopBackOff",
                    "message": "Container is restarting",
                }
            ],
        )
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="The container is explicitly crashing.",
        confidence=0.8,
        expected_outcome="The pod recovers.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.CRASH_LOOP,
        evidence_references=evidence_references,
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code in {
        "INVALID_EVIDENCE_REFERENCE",
        "INVALID_RESTART_JUSTIFICATION",
    }


@pytest.mark.parametrize(
    ("desired", "ready"),
    [
        (True, 1),
        (3, False),
        ("3", 1),
        (3, "1"),
    ],
)
def test_replica_references_reject_boolean_and_invalid_counts(
    desired,
    ready,
):
    context = make_context(
        evidence={
            "desired_replicas": desired,
            "ready_replicas": ready,
        },
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica state is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="context.evidence",
                key="desired_replicas",
            ),
            EvidenceReference(
                source="context.evidence",
                key="ready_replicas",
            ),
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION


def test_replica_references_reject_unrelated_evidence():
    context = make_context(
        evidence={
            "desired_replicas": 3,
            "ready_replicas": 1,
            "note": "unrelated",
        },
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica state is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="context.evidence",
                key="desired_replicas",
            ),
            EvidenceReference(
                source="context.evidence",
                key="ready_replicas",
            ),
            EvidenceReference(
                source="context.evidence",
                key="note",
            ),
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "INVALID_EVIDENCE_REFERENCE"


def test_replica_canonical_field_inconsistency_is_rejected():
    context = make_context(
        evidence={"desired_replicas": 3, "ready_replicas": 1},
        kubernetes=KubernetesEvidence(
            deployment={
                "desired_replicas": 4,
                "ready_replicas": 1,
            }
        ),
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica state is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(
                source="context.evidence",
                key="desired_replicas",
            ),
            EvidenceReference(
                source="kubernetes.deployment",
                key="desired_replicas",
            ),
            EvidenceReference(
                source="context.evidence",
                key="ready_replicas",
            ),
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "CONTRADICTORY_EVIDENCE"


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("desired_replicas", -1),
        ("ready_replicas", -1),
        ("available_replicas", -1),
    ],
)
def test_negative_replica_counts_are_rejected(field_name, value):
    evidence = {"desired_replicas": 3, "ready_replicas": 1}
    evidence[field_name] = value
    context = make_context(
        evidence=evidence,
        kubernetes=KubernetesEvidence(),
    )
    references = [
        EvidenceReference(source="context.evidence", key=key)
        for key in (
            "desired_replicas",
            "ready_replicas",
            "available_replicas",
        )
        if key in evidence
    ]

    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Replica state is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=references,
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "INVALID_RESTART_JUSTIFICATION"


def test_both_readiness_metrics_degraded_is_valid():
    context = make_context(
        evidence={
            "desired_replicas": 3,
            "ready_replicas": 1,
            "available_replicas": 2,
        },
        kubernetes=KubernetesEvidence(),
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="Both readiness metrics are degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(source="context.evidence", key="desired_replicas"),
            EvidenceReference(source="context.evidence", key="ready_replicas"),
            EvidenceReference(source="context.evidence", key="available_replicas"),
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.RESTART_RECOMMENDED


def test_ready_ready_available_degraded_is_no_action():
    context = make_context(
        evidence={
            "desired_replicas": 3,
            "ready_replicas": 3,
            "available_replicas": 1,
        },
        kubernetes=KubernetesEvidence(),
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="One readiness metric is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(source="context.evidence", key="desired_replicas"),
            EvidenceReference(source="context.evidence", key="ready_replicas"),
            EvidenceReference(source="context.evidence", key="available_replicas"),
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "INVALID_RESTART_JUSTIFICATION"


def test_available_ready_ready_degraded_is_no_action():
    context = make_context(
        evidence={
            "desired_replicas": 3,
            "ready_replicas": 1,
            "available_replicas": 3,
        },
        kubernetes=KubernetesEvidence(),
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="One readiness metric is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(source="context.evidence", key="desired_replicas"),
            EvidenceReference(source="context.evidence", key="ready_replicas"),
            EvidenceReference(source="context.evidence", key="available_replicas"),
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == PlanningStatus.NO_ACTION
    assert result.reason_code == "INVALID_RESTART_JUSTIFICATION"


@pytest.mark.parametrize(
    ("evidence", "expected_status"),
    [
        (
            {"desired_replicas": 3, "ready_replicas": 1},
            PlanningStatus.RESTART_RECOMMENDED,
        ),
        (
            {"desired_replicas": 3, "available_replicas": 1},
            PlanningStatus.RESTART_RECOMMENDED,
        ),
    ],
)
def test_only_one_readiness_metric_degraded_is_valid(
    evidence,
    expected_status,
):
    context = make_context(
        evidence=evidence,
        kubernetes=KubernetesEvidence(),
    )
    keys = ["desired_replicas"]
    keys.append(
        "ready_replicas"
        if "ready_replicas" in evidence
        else "available_replicas"
    )
    proposal = RemediationProposal(
        target_resource_key=context.resource_key,
        action="RESTART_DEPLOYMENT",
        rationale="One readiness metric is degraded.",
        confidence=0.8,
        expected_outcome="Replicas recover.",
        safety_considerations=["Human review is required."],
        restart_justification=RestartJustification.REPLICA_DEGRADATION,
        evidence_references=[
            EvidenceReference(source="context.evidence", key=key)
            for key in keys
        ],
    )
    provider = MockProvider(proposal)

    result = asyncio.run(
        RemediationPlanner(provider).plan(context, make_diagnosis())
    )

    assert result.status == expected_status
