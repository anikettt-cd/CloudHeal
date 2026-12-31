from copy import deepcopy
from datetime import UTC, datetime, timedelta

from cloudheal_engine.recovery.reconciler import (
    EXECUTOR_RECONCILIATION_GRACE_SECONDS,
    reconcile_recovery_attempts,
)

RESTARTED_AT = "cloudheal-recovery-test-random-marker"

COMPLETED_CONDITIONS = [
    {
        "type": "Progressing",
        "status": "True",
        "reason": "NewReplicaSetAvailable",
    }
]


def make_attempt(attempt_id=1, namespace="default", deployment="test-api"):
    return {
        "attempt_id": attempt_id,
        "details": {
            "execution_protocol": 3,
            "namespace": namespace,
            "deployment": deployment,
            "execution": {
                "stage": "RESTART_ACCEPTED",
                "restart_marker": RESTARTED_AT,
                "preflight": {
                    "generation": 4,
                    "template_restart_timestamp": None,
                },
                "restart_result": {
                    "accepted": True,
                    "restarted_at": RESTARTED_AT,
                },
            },
        },
    }


def healthy_status():
    return {
        "desired_replicas": 2,
        "replicas": 2,
        "ready_replicas": 2,
        "available_replicas": 2,
        "updated_replicas": 2,
        "generation": 5,
        "observed_generation": 5,
        "template_restart_timestamp": RESTARTED_AT,
        "conditions": COMPLETED_CONDITIONS,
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
    assert result["results"][0]["attempt_id"] == 1
    assert result["results"][0]["outcome"] == "SUCCEEDED"
    assert result["results"][0]["reason_code"] == (
        "DEPLOYMENT_CURRENTLY_HEALTHY"
    )


def test_classifies_insufficient_ready_replicas_as_degraded():
    status = healthy_status()
    status["ready_replicas"] = 1

    result = reconcile_recovery_attempts(
        [make_attempt()],
        lambda namespace, deployment: status,
    )

    assert result["degraded"] == 1
    assert result["results"][0]["outcome"] == "FAILED"
    assert result["results"][0]["reason_code"] == (
        "ROLLOUT_COMPLETE_BUT_UNHEALTHY"
    )


def test_classifies_unready_pod_as_degraded():
    status = healthy_status()
    status["pods"][1]["ready"] = False

    result = reconcile_recovery_attempts(
        [make_attempt()],
        lambda namespace, deployment: status,
    )

    assert result["degraded"] == 1
    assert result["results"][0]["outcome"] == "FAILED"


def test_classifies_non_running_pod_as_degraded():
    status = healthy_status()
    status["pods"][1]["phase"] = "Pending"

    result = reconcile_recovery_attempts(
        [make_attempt()],
        lambda namespace, deployment: status,
    )

    assert result["degraded"] == 1
    assert result["results"][0]["outcome"] == "FAILED"


def test_classifies_empty_pod_list_as_degraded():
    status = healthy_status()
    status["desired_replicas"] = 0
    status["replicas"] = 0
    status["ready_replicas"] = 0
    status["available_replicas"] = 0
    status["updated_replicas"] = 0
    status["pods"] = []

    result = reconcile_recovery_attempts(
        [make_attempt()],
        lambda namespace, deployment: status,
    )

    assert result["healthy"] == 1
    assert result["results"][0]["outcome"] == "SUCCEEDED"


def test_surge_replicas_prevent_rollout_success():
    status = healthy_status()
    status["replicas"] = 3

    result = reconcile_recovery_attempts(
        [make_attempt()],
        lambda namespace, deployment: status,
    )

    assert result["uncertain"] == 1
    assert result["results"][0]["outcome"] == "UNKNOWN"
    assert result["results"][0]["reason_code"] == "ROLLOUT_NOT_COMPLETE"


def test_unobserved_generation_prevents_rollout_success():
    status = healthy_status()
    status["observed_generation"] = 4

    result = reconcile_recovery_attempts(
        [make_attempt()],
        lambda namespace, deployment: status,
    )

    assert result["uncertain"] == 1
    assert result["results"][0]["reason_code"] == "ROLLOUT_NOT_COMPLETE"


def test_crash_after_mutation_before_acceptance_is_reconciled():
    marker = "cloudheal-recovery-random-crash-marker"
    attempt = {
        "attempt_id": 27,
        "details": {
            "execution_protocol": 3,
            "namespace": "default",
            "deployment": "test-api",
            "execution": {
                "stage": "RESTART_SUBMITTING",
                "restart_marker": marker,
                "preflight": {
                    "generation": 4,
                    "template_restart_timestamp": None,
                },
            },
        },
    }
    status = healthy_status()
    status["generation"] = 5
    status["observed_generation"] = 5
    status["template_restart_timestamp"] = marker

    result = reconcile_recovery_attempts(
        [attempt],
        lambda namespace, deployment: status,
    )

    assert result["healthy"] == 1
    assert result["results"][0]["outcome"] == "SUCCEEDED"


def test_v2_prepared_attempt_is_finalized_as_not_submitted():
    attempt = {
        "attempt_id": 28,
        "details": {
            "execution_protocol": 2,
            "namespace": "default",
            "deployment": "test-api",
            "execution": {
                "stage": "RESTART_PREPARED",
                "restart_marker": "cloudheal-recovery-28",
                "preflight": {"generation": 4},
            },
        },
    }

    result = reconcile_recovery_attempts(
        [attempt],
        lambda namespace, deployment: (_ for _ in ()).throw(
            AssertionError("Prepared attempts must not need a status read")
        ),
    )

    assert result["degraded"] == 1
    assert result["results"][0]["reason_code"] == "RESTART_NOT_SUBMITTED"


def test_stale_initializing_attempt_is_not_submitted():
    now = datetime(2026, 12, 31, tzinfo=UTC)
    attempt = {
        "attempt_id": 29,
        "status": "IN_PROGRESS",
        "updated_at": (
            now - timedelta(seconds=EXECUTOR_RECONCILIATION_GRACE_SECONDS + 1)
        ).isoformat(),
        "details": {
            "execution_protocol": 3,
            "namespace": "default",
            "deployment": "test-api",
            "execution": {"stage": "INITIALIZING"},
        },
    }

    result = reconcile_recovery_attempts(
        [attempt],
        lambda namespace, deployment: (_ for _ in ()).throw(
            AssertionError("An unsubmitted attempt needs no status lookup")
        ),
        now=now,
    )

    assert result["degraded"] == 1
    assert result["results"][0]["outcome"] == "FAILED"
    assert result["results"][0]["reason_code"] == "RESTART_NOT_SUBMITTED"


def test_recent_attempt_without_first_checkpoint_is_deferred():
    now = datetime(2026, 12, 31, tzinfo=UTC)
    attempt = {
        "attempt_id": 30,
        "status": "IN_PROGRESS",
        "updated_at": now.isoformat(),
        "details": {
            "execution_protocol": 3,
            "namespace": "default",
            "deployment": "test-api",
            "execution": {"stage": "INITIALIZING"},
        },
    }

    result = reconcile_recovery_attempts(
        [attempt],
        lambda namespace, deployment: (_ for _ in ()).throw(
            AssertionError("A recent executor must not be reconciled")
        ),
        now=now + timedelta(seconds=1),
    )

    assert result["results"] == [
        {
            "attempt_id": 30,
            "outcome": "IN_PROGRESS",
            "reason_code": "EXECUTOR_RECONCILIATION_GRACE",
        }
    ]
    assert result["degraded"] == 0


def test_recent_submission_is_not_finalized_while_request_may_be_in_flight():
    now = datetime(2026, 12, 31, tzinfo=UTC)
    attempt = {
        "attempt_id": 31,
        "status": "IN_PROGRESS",
        "updated_at": now.isoformat(),
        "details": {
            "execution_protocol": 3,
            "namespace": "default",
            "deployment": "test-api",
            "execution": {
                "stage": "RESTART_SUBMITTING",
                "restart_marker": "cloudheal-recovery-random-31",
                "preflight": {"generation": 4},
            },
        },
    }

    result = reconcile_recovery_attempts(
        [attempt],
        lambda namespace, deployment: (_ for _ in ()).throw(
            AssertionError("An in-flight submission must be deferred")
        ),
        now=now + timedelta(seconds=1),
    )

    assert result["results"][0]["outcome"] == "IN_PROGRESS"
    assert result["uncertain"] == 0


def test_stale_submission_without_kubernetes_evidence_stays_active():
    now = datetime(2026, 12, 31, tzinfo=UTC)
    attempt = {
        "attempt_id": 32,
        "status": "IN_PROGRESS",
        "updated_at": (
            now - timedelta(seconds=EXECUTOR_RECONCILIATION_GRACE_SECONDS + 1)
        ).isoformat(),
        "details": {
            "execution_protocol": 3,
            "namespace": "default",
            "deployment": "test-api",
            "execution": {
                "stage": "RESTART_SUBMITTING",
                "restart_marker": "cloudheal-recovery-random-32",
                "preflight": {"generation": 4},
            },
        },
    }

    result = reconcile_recovery_attempts(
        [attempt],
        lambda namespace, deployment: {
            **healthy_status(),
            "generation": 4,
            "observed_generation": 4,
            "template_restart_timestamp": None,
        },
        now=now,
    )

    assert result["results"][0]["outcome"] == "IN_PROGRESS"
    assert result["results"][0]["reason_code"] == (
        "SUBMISSION_OUTCOME_UNRESOLVED"
    )
    assert result["uncertain"] == 0


def test_preexisting_deployment_marker_cannot_satisfy_new_attempt():
    old_marker = "cloudheal-recovery-from-restored-database"
    attempt = {
        "attempt_id": 12,
        "status": "IN_PROGRESS",
        "updated_at": "2000-01-01T00:00:00+00:00",
        "details": {
            "execution_protocol": 3,
            "namespace": "default",
            "deployment": "test-api",
            "execution": {
                "stage": "RESTART_SUBMITTING",
                "restart_marker": "cloudheal-recovery-new-random-marker",
                "preflight": {
                    "generation": 4,
                    "template_restart_timestamp": old_marker,
                },
            },
        },
    }
    status = healthy_status()
    status["generation"] = 5
    status["observed_generation"] = 5
    status["template_restart_timestamp"] = old_marker

    result = reconcile_recovery_attempts(
        [attempt],
        lambda namespace, deployment: status,
    )

    assert result["results"][0]["outcome"] == "IN_PROGRESS"
    assert result["results"][0]["reason_code"] == (
        "SUBMISSION_OUTCOME_UNRESOLVED"
    )


def test_legacy_attempt_marker_is_not_trusted_for_reconciliation():
    old_marker = "cloudheal-recovery-33"
    attempt = {
        "attempt_id": 33,
        "status": "IN_PROGRESS",
        "updated_at": "2000-01-01T00:00:00+00:00",
        "details": {
            "execution_protocol": 2,
            "namespace": "default",
            "deployment": "test-api",
            "execution": {
                "stage": "RESTART_SUBMITTING",
                "restart_marker": old_marker,
                "preflight": {
                    "generation": 4,
                    "template_restart_timestamp": None,
                },
            },
        },
    }
    status = healthy_status()
    status["generation"] = 5
    status["observed_generation"] = 5
    status["template_restart_timestamp"] = old_marker

    result = reconcile_recovery_attempts(
        [attempt],
        lambda namespace, deployment: status,
    )

    assert result["results"][0]["outcome"] == "IN_PROGRESS"
    assert result["results"][0]["reason_code"] == (
        "SUBMISSION_OUTCOME_UNRESOLVED"
    )


def test_completed_rollout_ignores_old_terminating_pod():
    status = healthy_status()
    status["pods"].append(
        {
            "ready": False,
            "phase": "Running",
            "terminating": True,
        }
    )

    result = reconcile_recovery_attempts(
        [make_attempt()],
        lambda namespace, deployment: status,
    )

    assert result["healthy"] == 1
    assert result["results"][0]["outcome"] == "SUCCEEDED"


def test_nonzero_deployment_with_only_terminating_pods_remains_uncertain():
    status = healthy_status()
    status["pods"] = [
        {
            "ready": False,
            "phase": "Running",
            "terminating": True,
        },
        {
            "ready": False,
            "phase": "Running",
            "terminating": True,
        },
    ]

    result = reconcile_recovery_attempts(
        [make_attempt()],
        lambda namespace, deployment: status,
    )

    assert result["uncertain"] == 1
    assert result["degraded"] == 0
    assert result["results"][0]["outcome"] == "UNKNOWN"
    assert result["results"][0]["reason_code"] == "POD_SNAPSHOT_INCOMPLETE"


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
    assert result["results"][0]["reason_code"] == "RESTART_OUTCOME_UNCERTAIN"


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
        "SUCCEEDED",
        "UNKNOWN",
        "SUCCEEDED",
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
