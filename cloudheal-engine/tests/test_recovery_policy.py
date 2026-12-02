import pytest

from cloudheal_engine.policies.recovery_policy import evaluate_recovery_action


@pytest.fixture
def degraded_incident():
    return {
        "incident_id": 1,
        "status": "OPEN",
        "classification": "DEPLOYMENT_DEGRADED",
        "evidence": {
            "desired_replicas": 3,
            "ready_replicas": 1,
            "available_replicas": 1,
            "reasons": ["READY_REPLICAS_BELOW_DESIRED"],
        },
    }


def test_allows_supported_action_for_degraded_incident(degraded_incident):
    result = evaluate_recovery_action(degraded_incident, "RESTART_DEPLOYMENT")

    assert result["allowed"] is True
    assert result["reason_code"] == "POLICY_APPROVED"


@pytest.mark.parametrize(
    ("action", "reason_code"),
    [
        ("DELETE_CLUSTER", "UNSUPPORTED_ACTION"),
        ("SCALE_DEPLOYMENT", "UNSUPPORTED_ACTION"),
    ],
)
def test_blocks_unsupported_actions(degraded_incident, action, reason_code):
    result = evaluate_recovery_action(degraded_incident, action)

    assert result["allowed"] is False
    assert result["reason_code"] == reason_code


def test_blocks_duplicate_recovery(degraded_incident):
    result = evaluate_recovery_action(
        degraded_incident,
        "RESTART_DEPLOYMENT",
        recovery_in_progress=True,
    )

    assert result["reason_code"] == "RECOVERY_ALREADY_IN_PROGRESS"


def test_blocks_kubernetes_native_recovery_in_progress(degraded_incident):
    result = evaluate_recovery_action(
        degraded_incident,
        "RESTART_DEPLOYMENT",
        kubernetes_recovery_in_progress=True,
    )

    assert result["reason_code"] == "KUBERNETES_RECOVERY_IN_PROGRESS"


def test_blocks_missing_incident():
    result = evaluate_recovery_action(None, "RESTART_DEPLOYMENT")

    assert result["reason_code"] == "INVALID_INCIDENT"


def test_blocks_resolved_incident(degraded_incident):
    degraded_incident["status"] = "RESOLVED"

    result = evaluate_recovery_action(degraded_incident, "RESTART_DEPLOYMENT")

    assert result["reason_code"] == "INCIDENT_NOT_OPEN"


def test_blocks_unsupported_classification(degraded_incident):
    degraded_incident["classification"] = "UNKNOWN_FAILURE"

    result = evaluate_recovery_action(degraded_incident, "RESTART_DEPLOYMENT")

    assert result["reason_code"] == "UNSUPPORTED_CLASSIFICATION"


@pytest.mark.parametrize(
    "evidence",
    [
        None,
        "invalid",
        {},
        {"reasons": []},
        {"reasons": "READY_REPLICAS_BELOW_DESIRED"},
    ],
)
def test_blocks_missing_or_malformed_evidence(degraded_incident, evidence):
    degraded_incident["evidence"] = evidence

    result = evaluate_recovery_action(degraded_incident, "RESTART_DEPLOYMENT")

    assert result["reason_code"] == "MISSING_EVIDENCE"


def test_blocks_insufficient_capacity(degraded_incident):
    result = evaluate_recovery_action(
        degraded_incident,
        "RESTART_DEPLOYMENT",
        capacity_available=False,
    )

    assert result["reason_code"] == "CAPACITY_INSUFFICIENT"


def test_blocks_unknown_capacity_when_capacity_is_required(degraded_incident):
    result = evaluate_recovery_action(
        degraded_incident,
        "RESTART_DEPLOYMENT",
        capacity_available=None,
        capacity_required=True,
    )

    assert result["reason_code"] == "CAPACITY_UNKNOWN"


def test_allows_unknown_capacity_when_capacity_is_not_required(degraded_incident):
    result = evaluate_recovery_action(
        degraded_incident,
        "RESTART_DEPLOYMENT",
        capacity_available=None,
        capacity_required=False,
    )

    assert result["allowed"] is True


@pytest.mark.parametrize("desired_replicas", [0, -1])
def test_blocks_non_positive_desired_replicas(
    degraded_incident,
    desired_replicas,
):
    degraded_incident["evidence"]["desired_replicas"] = desired_replicas

    result = evaluate_recovery_action(degraded_incident, "RESTART_DEPLOYMENT")

    assert result["reason_code"] == "CAPACITY_INSUFFICIENT"
