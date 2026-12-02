from copy import deepcopy

from cloudheal_engine.recovery.reconciler import reconcile_recovery_attempts


def make_attempt(attempt_id=1, namespace="default", deployment="test-api"):
    return {
        "attempt_id": attempt_id,
        "details": {
            "namespace": namespace,
            "deployment": deployment,
        },
    }


def healthy_status():
    return {
        "desired_replicas": 2,
        "ready_replicas": 2,
        "available_replicas": 2,
        "pods": [
            {"ready": True, "phase": "Running"},
            {"ready": True, "phase": "Running"},
        ],
    }


def test_classifies_healthy_deployment():
    result = reconcile_recovery_attempts(
        [make_attempt()],
        lambda namespace, deployment: healthy_status(),
    )

    assert result["examined"] == 1
    assert result["healthy"] == 1
    assert result["degraded"] == 0
    assert result["uncertain"] == 0
    assert result["results"] == [
        {
            "attempt_id": 1,
            "outcome": "HEALTHY",
            "reason_code": "DEPLOYMENT_CURRENTLY_HEALTHY",
        }
    ]


def test_classifies_insufficient_ready_replicas_as_degraded():
    status = healthy_status()
    status["ready_replicas"] = 1

    result = reconcile_recovery_attempts(
        [make_attempt()],
        lambda namespace, deployment: status,
    )

    assert result["degraded"] == 1
    assert result["results"][0]["reason_code"] == "DEPLOYMENT_STILL_DEGRADED"


def test_classifies_unready_pod_as_degraded():
    status = healthy_status()
    status["pods"][1]["ready"] = False

    result = reconcile_recovery_attempts(
        [make_attempt()],
        lambda namespace, deployment: status,
    )

    assert result["degraded"] == 1


def test_classifies_non_running_pod_as_degraded():
    status = healthy_status()
    status["pods"][1]["phase"] = "Pending"

    result = reconcile_recovery_attempts(
        [make_attempt()],
        lambda namespace, deployment: status,
    )

    assert result["degraded"] == 1


def test_classifies_empty_pod_list_as_degraded():
    status = healthy_status()
    status["desired_replicas"] = 0
    status["ready_replicas"] = 0
    status["available_replicas"] = 0
    status["pods"] = []

    result = reconcile_recovery_attempts(
        [make_attempt()],
        lambda namespace, deployment: status,
    )

    assert result["degraded"] == 1


def test_missing_target_metadata_is_uncertain_without_status_lookup():
    lookup_calls = []

    def get_status(namespace, deployment):
        lookup_calls.append((namespace, deployment))
        return healthy_status()

    result = reconcile_recovery_attempts(
        [make_attempt(namespace="")],
        get_status,
    )

    assert result["uncertain"] == 1
    assert result["results"][0]["reason_code"] == "TARGET_METADATA_MISSING"
    assert lookup_calls == []


def test_status_lookup_error_is_uncertain():
    def get_status(namespace, deployment):
        raise RuntimeError("Kubernetes API unavailable")

    result = reconcile_recovery_attempts([make_attempt()], get_status)

    assert result["uncertain"] == 1
    assert result["results"][0]["reason_code"] == "INFRASTRUCTURE_STATUS_UNAVAILABLE"


def test_malformed_status_is_uncertain():
    result = reconcile_recovery_attempts(
        [make_attempt()],
        lambda namespace, deployment: {},
    )

    assert result["uncertain"] == 1
    assert result["results"][0]["reason_code"] == "INFRASTRUCTURE_STATUS_UNAVAILABLE"


def test_continues_reconciling_after_one_attempt_fails():
    attempts = [
        make_attempt(attempt_id=1),
        make_attempt(attempt_id=2, deployment="broken-api"),
        make_attempt(attempt_id=3, deployment="healthy-api"),
    ]

    def get_status(namespace, deployment):
        if deployment == "broken-api":
            raise RuntimeError("Kubernetes API unavailable")
        return healthy_status()

    result = reconcile_recovery_attempts(attempts, get_status)

    assert result["examined"] == 3
    assert result["healthy"] == 2
    assert result["uncertain"] == 1
    assert [item["outcome"] for item in result["results"]] == [
        "HEALTHY",
        "UNKNOWN",
        "HEALTHY",
    ]


def test_does_not_mutate_attempt_records():
    attempts = [make_attempt()]
    original = deepcopy(attempts)

    reconcile_recovery_attempts(
        attempts,
        lambda namespace, deployment: healthy_status(),
    )

    assert attempts == original


def test_empty_attempt_list_returns_empty_summary():
    result = reconcile_recovery_attempts([], lambda namespace, deployment: {})

    assert result == {
        "examined": 0,
        "healthy": 0,
        "degraded": 0,
        "uncertain": 0,
        "results": [],
    }
