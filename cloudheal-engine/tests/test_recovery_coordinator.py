from unittest.mock import Mock

from cloudheal_engine.recovery.coordinator import coordinate_recovery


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


def make_store(claimed=True):
    store = Mock()
    store.claim_recovery_attempt.return_value = {
        "claimed": claimed,
        "attempt_id": 12,
        "reason_code": "RECOVERY_ALREADY_ACTIVE",
    }
    return store


def test_claims_recovery_without_executing_it():
    store = make_store()

    result = coordinate_recovery(make_detection(), recovery_store=store)

    assert result["accepted"] is True
    assert result["attempt_id"] == 12
    assert result["execution_started"] is False

    store.claim_recovery_attempt.assert_called_once_with(
        incident_id=7,
        action="RESTART_DEPLOYMENT",
        details={
            "namespace": "default",
            "deployment": "test-api",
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


def test_rejects_invalid_detection_without_claiming():
    store = make_store()

    result = coordinate_recovery({}, recovery_store=store)

    assert result["accepted"] is False
    assert result["reason_code"] == "INVALID_INCIDENT"
    store.claim_recovery_attempt.assert_not_called()


def test_rejects_missing_target_without_claiming():
    detection = make_detection()
    detection["namespace"] = ""
    store = make_store()

    result = coordinate_recovery(detection, recovery_store=store)

    assert result["accepted"] is False
    assert result["reason_code"] == "INVALID_TARGET"
    store.claim_recovery_attempt.assert_not_called()


def test_policy_block_prevents_claim():
    store = make_store()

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
    store = make_store(claimed=False)

    result = coordinate_recovery(make_detection(), recovery_store=store)

    assert result["accepted"] is False
    assert result["stage"] == "CLAIM"
    assert result["reason_code"] == "RECOVERY_ALREADY_ACTIVE"
    assert result["attempt_id"] == 12


def test_invalid_incident_id_prevents_claim():
    detection = make_detection()
    detection["incident"]["incident_id"] = None
    store = make_store()

    result = coordinate_recovery(detection, recovery_store=store)

    assert result["accepted"] is False
    assert result["reason_code"] == "INVALID_INCIDENT_ID"
    store.claim_recovery_attempt.assert_not_called()


def test_boolean_incident_id_is_rejected():
    detection = make_detection()
    detection["incident"]["incident_id"] = True
    store = make_store()

    result = coordinate_recovery(detection, recovery_store=store)

    assert result["accepted"] is False
    assert result["reason_code"] == "INVALID_INCIDENT_ID"
    store.claim_recovery_attempt.assert_not_called()


def test_kubernetes_recovery_in_progress_prevents_claim():
    store = make_store()

    result = coordinate_recovery(
        make_detection(),
        recovery_store=store,
        kubernetes_recovery_in_progress=True,
    )

    assert result["accepted"] is False
    assert result["stage"] == "POLICY"
    assert result["reason_code"] == "KUBERNETES_RECOVERY_IN_PROGRESS"
    store.claim_recovery_attempt.assert_not_called()


def test_preserves_positional_action_and_trigger_arguments():
    store = make_store()

    result = coordinate_recovery(
        make_detection(),
        "RESTART_DEPLOYMENT",
        "automatic",
        recovery_store=store,
    )

    assert result["accepted"] is True
    assert store.claim_recovery_attempt.call_args.kwargs["details"]["trigger"] == "automatic"
