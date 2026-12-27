import math

import pytest
from pydantic import ValidationError

import cloudheal_ai.diagnosis as diagnosis_package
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


@pytest.mark.parametrize(
    "confidence",
    [True, False, math.nan, math.inf, -math.inf],
)
def test_confidence_rejects_booleans_and_non_finite_values(confidence):
    with pytest.raises(ValidationError):
        DiagnosisResult(
            summary="Deployment degraded",
            suspected_root_cause="Unknown",
            confidence=confidence,
        )


@pytest.mark.parametrize("confidence", [0.0, 0.5, 1.0])
def test_confidence_accepts_finite_in_range_values(confidence):
    result = DiagnosisResult(
        summary="Deployment degraded",
        suspected_root_cause="Unknown",
        confidence=confidence,
    )

    assert result.confidence == confidence
    assert result.requires_human_review is True


@pytest.mark.parametrize("confidence", ["0", "0.5", "1", "true"])
def test_confidence_rejects_numeric_strings_and_text(confidence):
    with pytest.raises(ValidationError):
        DiagnosisResult(
            summary="Deployment degraded",
            suspected_root_cause="Unknown",
            confidence=confidence,
        )


@pytest.mark.parametrize("confidence", [0, 1])
def test_confidence_accepts_integer_boundaries(confidence):
    result = DiagnosisResult(
        summary="Deployment degraded",
        suspected_root_cause="Unknown",
        confidence=confidence,
    )

    assert result.confidence == float(confidence)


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


@pytest.mark.parametrize(
    "field_name",
    ["summary", "suspected_root_cause"],
)
@pytest.mark.parametrize("value", ["", " ", "\n\t"])
def test_whitespace_only_text_is_rejected(field_name, value):
    values = {
        "summary": "Deployment degraded",
        "suspected_root_cause": "Unknown",
        "confidence": 0.5,
    }
    values[field_name] = value

    with pytest.raises(ValidationError):
        DiagnosisResult(**values)


@pytest.mark.parametrize(
    "field_name",
    [
        "contributing_factors",
        "supporting_evidence",
        "missing_information",
    ],
)
@pytest.mark.parametrize("entry", ["", " ", "\n\t", 42, None])
def test_invalid_list_entries_are_rejected(field_name, entry):
    values = {
        "summary": "Deployment degraded",
        "suspected_root_cause": "Unknown",
        "confidence": 0.5,
        field_name: [entry],
    }

    with pytest.raises(ValidationError):
        DiagnosisResult(**values)


def test_human_review_cannot_be_disabled():
    with pytest.raises(ValidationError):
        DiagnosisResult(
            summary="Deployment degraded",
            suspected_root_cause="Unknown",
            confidence=0.5,
            requires_human_review=False,
        )


@pytest.mark.parametrize(
    "requires_human_review",
    [1, 0, "true", "false", None],
)
def test_human_review_requires_actual_boolean(
    requires_human_review,
):
    with pytest.raises(ValidationError):
        DiagnosisResult(
            summary="Deployment degraded",
            suspected_root_cause="Unknown",
            confidence=0.5,
            requires_human_review=requires_human_review,
        )


def test_human_review_default_remains_true():
    result = DiagnosisResult(
        summary="Deployment degraded",
        suspected_root_cause="Unknown",
        confidence=0.5,
    )

    assert result.requires_human_review is True


def test_diagnosis_package_exports_public_classes():
    assert diagnosis_package.DiagnosisResult is DiagnosisResult
    assert diagnosis_package.IncidentContext.__name__ == "IncidentContext"
    assert (
        diagnosis_package.RecoveryAttemptContext.__name__
        == "RecoveryAttemptContext"
    )
    assert diagnosis_package.KubernetesEvidence.__name__ == "KubernetesEvidence"

    for name in (
        "DiagnosisResult",
        "IncidentContext",
        "RecoveryAttemptContext",
        "KubernetesEvidence",
    ):
        assert name in diagnosis_package.__all__
