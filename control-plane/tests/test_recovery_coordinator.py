from unittest.mock import Mock, patch

from cloudheal_engine.recovery.coordinator import (
    coordinate_recovery,
)


def make_detection():
    return {
        "namespace": "default",
        "deployment": "test-api",
        "incident": {
            "incident_id": 7,
            "status": "OPEN",
            "classification": "DEPLOYMENT_DEGRADED",
            "evidence": {
                "reasons": ["READY_REPLICAS_BELOW_DESIRED"],
            },
        },
    }


def test_claims_recovery_without_executing_it():
    store = Mock()
    store.claim_recovery_attempt.return_value = {
        "claimed": True,
        "attempt_id": 12,
    }

    with patch(
        "cloudheal_engine.recovery.coordinator.secrets.token_urlsafe",
        return_value="random-token",
    ):
        result = coordinate_recovery(
            make_detection(),
            recovery_store=store,
        )

    assert result["accepted"] is True
    assert result["attempt_id"] == 12
    assert result["execution_started"] is False
    assert result["restart_marker"] == "cloudheal-recovery-random-token"

    store.claim_recovery_attempt.assert_called_once_with(
        incident_id=7,
        action="RESTART_DEPLOYMENT",
        details={
            "execution_protocol": 3,
            "namespace": "default",
            "deployment": "test-api",
            "execution": {
                "stage": "INITIALIZING",
                "restart_marker": "cloudheal-recovery-random-token",
            },
            "resource_key": "kubernetes:deployment:default:test-api",
            "trigger": "manual",
            "policy": {
                "allowed": True,
                "reason_code": "POLICY_APPROVED",
                "reason": (
                    "The action passed the current recovery policy checks."
                ),
            },
        },
    )


def test_restart_marker_is_fresh_when_database_attempt_id_is_reused():
    first_store = Mock()
    first_store.claim_recovery_attempt.return_value = {
        "claimed": True,
        "attempt_id": 12,
    }
    restored_store = Mock()
    restored_store.claim_recovery_attempt.return_value = {
        "claimed": True,
        "attempt_id": 12,
    }

    with patch(
        "cloudheal_engine.recovery.coordinator.secrets.token_urlsafe",
        side_effect=["before-restore", "after-restore"],
    ):
        first = coordinate_recovery(
            make_detection(),
            recovery_store=first_store,
        )
        restored = coordinate_recovery(
            make_detection(),
            recovery_store=restored_store,
        )

    assert first["attempt_id"] == restored["attempt_id"]
    assert first["restart_marker"] != restored["restart_marker"]
    assert (
        restored_store.claim_recovery_attempt.call_args.kwargs["details"]
        ["execution"]["restart_marker"]
        == restored["restart_marker"]
    )


def test_restart_marker_differs_from_preflight_annotation():
    store = Mock()
    store.claim_recovery_attempt.return_value = {
        "claimed": True,
        "attempt_id": 12,
    }

    with patch(
        "cloudheal_engine.recovery.coordinator.secrets.token_urlsafe",
        side_effect=["preexisting-marker", "fresh-marker"],
    ):
        result = coordinate_recovery(
            make_detection(),
            recovery_store=store,
            preflight_restart_marker=(
                "cloudheal-recovery-preexisting-marker"
            ),
        )

    assert result["restart_marker"] == "cloudheal-recovery-fresh-marker"
    assert result["restart_marker"] != "cloudheal-recovery-preexisting-marker"
    assert (
        store.claim_recovery_attempt.call_args.kwargs["details"]
        ["execution"]["restart_marker"]
        == result["restart_marker"]
    )


def test_rejects_invalid_detection_without_claiming():
    store = Mock()

    result = coordinate_recovery(
        {},
        recovery_store=store,
    )

    assert result["accepted"] is False
    assert result["reason_code"] == "INVALID_INCIDENT"
    store.claim_recovery_attempt.assert_not_called()


def test_rejects_missing_target_without_claiming():
    detection = make_detection()
    detection["namespace"] = ""
    store = Mock()

    result = coordinate_recovery(
        detection,
        recovery_store=store,
    )

    assert result["accepted"] is False
    assert result["reason_code"] == "INVALID_TARGET"
    store.claim_recovery_attempt.assert_not_called()


def test_policy_block_prevents_claim():
    store = Mock()

    result = coordinate_recovery(
        make_detection(),
        action="DELETE_CLUSTER",
        recovery_store=store,
    )

    assert result["accepted"] is False
    assert result["stage"] == "POLICY"
    assert result["reason_code"] == "UNSUPPORTED_ACTION"
    store.claim_recovery_attempt.assert_not_called()


def test_duplicate_claim_is_rejected():
    store = Mock()
    store.claim_recovery_attempt.return_value = {
        "claimed": False,
        "reason_code": "RECOVERY_ALREADY_ACTIVE",
        "attempt_id": 12,
    }

    result = coordinate_recovery(
        make_detection(),
        recovery_store=store,
    )

    assert result["accepted"] is False
    assert result["stage"] == "CLAIM"
    assert result["reason_code"] == "RECOVERY_ALREADY_ACTIVE"
    assert result["attempt_id"] == 12


def test_invalid_incident_id_prevents_claim():
    detection = make_detection()
    detection["incident"]["incident_id"] = None
    store = Mock()

    result = coordinate_recovery(
        detection,
        recovery_store=store,
    )

    assert result["accepted"] is False
    assert result["reason_code"] == "INVALID_INCIDENT_ID"
    store.claim_recovery_attempt.assert_not_called()

def test_preserves_positional_action_and_trigger_arguments():
    store = Mock()
    store.claim_recovery_attempt.return_value = {
        "claimed": True,
        "attempt_id": 15,
    }

    result = coordinate_recovery(
        make_detection(),
        "RESTART_DEPLOYMENT",
        "automatic",
        recovery_store=store,
    )

    assert result["accepted"] is True

    call_details = store.claim_recovery_attempt.call_args.kwargs["details"]
    assert call_details["trigger"] == "automatic"
