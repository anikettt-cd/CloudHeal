import math

import pytest
from pydantic import ValidationError

from cloudheal_ai.planning.models import (
    EvidenceReference,
    RemediationProposal,
    RestartJustification,
)


def test_valid_remediation_proposal():
    proposal = RemediationProposal(
        target_resource_key="kubernetes:deployment:default:video-api",
        action="RESTART_DEPLOYMENT",
        rationale="Deployment pods are repeatedly restarting.",
        confidence=0.85,
        expected_outcome="Restore healthy deployment replicas.",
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

    assert proposal.action == "RESTART_DEPLOYMENT"
    assert proposal.requires_human_review is True
    assert proposal.safety_considerations == []


def test_no_action_is_valid():
    proposal = RemediationProposal(
        target_resource_key="kubernetes:deployment:default:video-api",
        action=None,
        rationale="Available evidence is insufficient.",
        confidence=0.4,
        expected_outcome="Collect additional diagnostic evidence.",
    )

    assert proposal.action is None


def test_unsupported_action_is_rejected():
    with pytest.raises(ValidationError):
        RemediationProposal(
            target_resource_key="kubernetes:deployment:default:video-api",
            action="DELETE_DEPLOYMENT",
            rationale="Test",
            confidence=0.5,
            expected_outcome="Test",
        )


@pytest.mark.parametrize("confidence", [-0.1, 1.1])
def test_confidence_outside_range_is_rejected(confidence):
    with pytest.raises(ValidationError):
        RemediationProposal(
            target_resource_key="kubernetes:deployment:default:video-api",
            action=None,
            rationale="Test",
            confidence=confidence,
            expected_outcome="Test",
        )


@pytest.mark.parametrize(
    "confidence",
    [True, False, math.nan, math.inf, -math.inf],
)
def test_confidence_rejects_booleans_and_non_finite_values(confidence):
    with pytest.raises(ValidationError):
        RemediationProposal(
            target_resource_key="kubernetes:deployment:default:video-api",
            action=None,
            rationale="Test",
            confidence=confidence,
            expected_outcome="Test",
        )


@pytest.mark.parametrize("confidence", [0.0, 1.0])
def test_confidence_accepts_boundary_values(confidence):
    proposal = RemediationProposal(
        target_resource_key="kubernetes:deployment:default:video-api",
        action=None,
        rationale="Test",
        confidence=confidence,
        expected_outcome="Test",
    )

    assert proposal.confidence == confidence
    assert proposal.requires_human_review is True


def test_empty_rationale_is_rejected():
    with pytest.raises(ValidationError):
        RemediationProposal(
            target_resource_key="kubernetes:deployment:default:video-api",
            action=None,
            rationale="",
            confidence=0.5,
            expected_outcome="Test",
        )


def test_unauthorized_fields_are_rejected():
    with pytest.raises(ValidationError):
        RemediationProposal(
            target_resource_key="kubernetes:deployment:default:video-api",
            action="RESTART_DEPLOYMENT",
            rationale="Test",
            confidence=0.5,
            expected_outcome="Test",
            approved_for_execution=True,
            restart_justification=RestartJustification.REPLICA_DEGRADATION,
            evidence_references=[
                EvidenceReference(
                    source="kubernetes.deployment",
                    key="desired_replicas",
                ),
            ],
        )


def test_human_review_cannot_be_disabled():
    with pytest.raises(ValidationError, match="must require human review"):
        RemediationProposal(
            target_resource_key="kubernetes:deployment:default:video-api",
            action="RESTART_DEPLOYMENT",
            rationale="Test",
            confidence=0.5,
            expected_outcome="Test",
            requires_human_review=False,
            restart_justification=RestartJustification.REPLICA_DEGRADATION,
            evidence_references=[
                EvidenceReference(
                    source="kubernetes.deployment",
                    key="desired_replicas",
                ),
            ],
        )


@pytest.mark.parametrize(
    "requires_human_review",
    [False, 1, 0, "true", "false", None],
)
def test_human_review_requires_actual_boolean_true(
    requires_human_review,
):
    with pytest.raises(ValidationError):
        RemediationProposal(
            target_resource_key="kubernetes:deployment:default:video-api",
            action=None,
            rationale="Test",
            confidence=0.5,
            expected_outcome="Test",
            requires_human_review=requires_human_review,
        )


def test_human_review_default_is_true():
    proposal = RemediationProposal(
        target_resource_key="kubernetes:deployment:default:video-api",
        action=None,
        rationale="Test",
        confidence=0.5,
        expected_outcome="Test",
    )

    assert proposal.requires_human_review is True


@pytest.mark.parametrize(
    "field_name",
    ["rationale", "expected_outcome"],
)
@pytest.mark.parametrize("value", ["", " ", "\n\t"])
def test_proposal_text_fields_reject_whitespace(field_name, value):
    values = {
        "target_resource_key": "kubernetes:deployment:default:video-api",
        "action": None,
        "rationale": "Collect additional evidence.",
        "confidence": 0.5,
        "expected_outcome": "Do not change the deployment.",
        "requires_human_review": True,
    }
    values[field_name] = value

    with pytest.raises(ValidationError):
        RemediationProposal(**values)


@pytest.mark.parametrize("entry", ["", " ", "\n\t", None, 7])
def test_safety_considerations_reject_blank_or_invalid_entries(entry):
    with pytest.raises(ValidationError):
        RemediationProposal(
            target_resource_key="kubernetes:deployment:default:video-api",
            action="RESTART_DEPLOYMENT",
            rationale="Deployment replicas are unavailable.",
            confidence=0.5,
            expected_outcome="Deployment replicas may recover.",
            safety_considerations=[entry],
            restart_justification=RestartJustification.REPLICA_DEGRADATION,
            evidence_references=[
                EvidenceReference(
                    source="kubernetes.deployment",
                    key="desired_replicas",
                ),
            ],
        )


@pytest.mark.parametrize("target", ["", " ", "\n\t"])
def test_target_resource_key_rejects_blank_values(target):
    with pytest.raises(ValidationError):
        RemediationProposal(
            target_resource_key=target,
            action=None,
            rationale="Collect additional evidence.",
            confidence=0.5,
            expected_outcome="Do not change the deployment.",
        )


@pytest.mark.parametrize("confidence", ["0.5", "true", True, False])
def test_proposal_confidence_rejects_strings_and_booleans(confidence):
    with pytest.raises(ValidationError):
        RemediationProposal(
            target_resource_key="kubernetes:deployment:default:video-api",
            action=None,
            rationale="Collect additional evidence.",
            confidence=confidence,
            expected_outcome="Do not change the deployment.",
        )


@pytest.mark.parametrize(
    ("source", "index"),
    [
        ("kubernetes.pods", None),
        ("kubernetes.events", None),
        ("context.evidence", 0),
        ("kubernetes.deployment", 0),
    ],
)
def test_evidence_reference_source_index_combinations(
    source,
    index,
):
    with pytest.raises(ValidationError):
        EvidenceReference(
            source=source,
            index=index,
            key="ready_replicas",
        )


@pytest.mark.parametrize("index", [-1, True, 1.0])
def test_evidence_reference_rejects_invalid_indexes(index):
    with pytest.raises(ValidationError):
        EvidenceReference(
            source="kubernetes.pods",
            index=index,
            key="phase",
        )


@pytest.mark.parametrize("key", ["", " ", "\n\t"])
def test_evidence_reference_rejects_blank_keys(key):
    with pytest.raises(ValidationError):
        EvidenceReference(
            source="kubernetes.pods",
            index=0,
            key=key,
        )


def test_restart_requires_justification_and_references():
    with pytest.raises(ValidationError):
        RemediationProposal(
            target_resource_key="kubernetes:deployment:default:video-api",
            action="RESTART_DEPLOYMENT",
            rationale="Replicas are unavailable.",
            confidence=0.75,
            expected_outcome="Replicas recover.",
        )


def test_no_action_rejects_restart_justification_and_references():
    with pytest.raises(ValidationError):
        RemediationProposal(
            target_resource_key="kubernetes:deployment:default:video-api",
            action=None,
            rationale="No action is recommended.",
            confidence=0.5,
            expected_outcome="Leave the deployment unchanged.",
            restart_justification=RestartJustification.REPLICA_DEGRADATION,
            evidence_references=[
                EvidenceReference(
                    source="kubernetes.deployment",
                    key="desired_replicas",
                )
            ],
        )


def test_missing_restart_evidence_references_are_rejected():
    with pytest.raises(ValidationError):
        RemediationProposal(
            target_resource_key="kubernetes:deployment:default:video-api",
            action="RESTART_DEPLOYMENT",
            rationale="Replica state is degraded.",
            confidence=0.75,
            expected_outcome="Replicas recover.",
            restart_justification=RestartJustification.REPLICA_DEGRADATION,
            evidence_references=[],
        )
