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
