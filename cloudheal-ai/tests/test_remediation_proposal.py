import math

import pytest
from pydantic import ValidationError

from cloudheal_ai.planning.models import RemediationProposal


def test_valid_remediation_proposal():
    proposal = RemediationProposal(
        target_resource_key="kubernetes:deployment:default:video-api",
        action="RESTART_DEPLOYMENT",
        rationale="Deployment pods are repeatedly restarting.",
        confidence=0.85,
        expected_outcome="Restore healthy deployment replicas.",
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
