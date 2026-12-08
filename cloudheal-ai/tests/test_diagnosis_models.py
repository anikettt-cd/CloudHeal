import pytest
from pydantic import ValidationError

from cloudheal_ai.diagnosis.models import DiagnosisResult


def test_valid_diagnosis():
    result = DiagnosisResult(
        summary="Deployment has unavailable replicas.",
        suspected_root_cause="Pods are repeatedly restarting.",
        confidence=0.85,
        supporting_evidence=["max_restart_count=7"],
    )

    assert result.confidence == 0.85
    assert result.requires_human_review is True
    assert result.contributing_factors == []


@pytest.mark.parametrize("confidence", [-0.1, 1.1])
def test_confidence_outside_range_is_rejected(confidence):
    with pytest.raises(ValidationError):
        DiagnosisResult(
            summary="Deployment degraded",
            suspected_root_cause="Unknown",
            confidence=confidence,
        )


def test_empty_summary_is_rejected():
    with pytest.raises(ValidationError):
        DiagnosisResult(
            summary="",
            suspected_root_cause="Unknown",
            confidence=0.5,
        )


def test_unexpected_fields_are_rejected():
    with pytest.raises(ValidationError):
        DiagnosisResult(
            summary="Deployment degraded",
            suspected_root_cause="Unknown",
            confidence=0.5,
            approved_for_recovery=True,
        )
