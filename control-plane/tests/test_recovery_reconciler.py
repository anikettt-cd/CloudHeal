from cloudheal_control_plane.self_healing.recovery_reconciler import (
    reconcile_recovery_attempts,
)

RESTARTED_AT = "cloudheal-recovery-test-random-marker"


def make_attempt(**overrides):
    attempt = {
        "attempt_id": 7,
        "incident_id": 3,
        "action": "RESTART_DEPLOYMENT",
        "status": "IN_PROGRESS",
        "updated_at": "2000-01-01T00:00:00+00:00",
        "details": {
            "execution_protocol": 3,
            "namespace": "default",
            "deployment": "api",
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
    attempt.update(overrides)
    return attempt


def healthy_deployment():
    return {
        "desired_replicas": 2,
        "replicas": 2,
        "ready_replicas": 2,
        "available_replicas": 2,
        "updated_replicas": 2,
        "generation": 5,
        "observed_generation": 5,
        "template_restart_timestamp": RESTARTED_AT,
        "conditions": [
            {
                "type": "Progressing",
                "status": "True",
                "reason": "NewReplicaSetAvailable",
            }
        ],
        "pods": [
            {"name": "api-1", "phase": "Running", "ready": True},
            {"name": "api-2", "phase": "Running", "ready": True},
        ],
    }


def degraded_deployment():
    return {
        "desired_replicas": 2,
        "replicas": 2,
        "ready_replicas": 1,
        "available_replicas": 1,
        "updated_replicas": 2,
        "generation": 5,
        "observed_generation": 5,
        "template_restart_timestamp": RESTARTED_AT,
        "conditions": [
            {
                "type": "Progressing",
                "status": "False",
                "reason": "ProgressDeadlineExceeded",
            }
        ],
        "pods": [
            {"name": "api-1", "phase": "Running", "ready": True},
            {"name": "api-2", "phase": "Pending", "ready": False},
        ],
    }


def test_reports_healthy_deployment_and_finalizes_attempt():
    result = reconcile_recovery_attempts(
        get_attempts_fn=lambda: [make_attempt()],
        get_status_fn=lambda namespace, deployment: healthy_deployment(),
        finish_fn=lambda **kwargs: {"updated": True},
    )

    assert result["examined"] == 1
    assert result["healthy"] == 1
    assert result["degraded"] == 0
    assert result["uncertain"] == 0
    assert result["results"][0]["outcome"] == "SUCCEEDED"
    assert result["results"][0]["reason_code"] == (
        "DEPLOYMENT_CURRENTLY_HEALTHY"
    )


def test_reports_degraded_deployment_and_finalizes_attempt():
    result = reconcile_recovery_attempts(
        get_attempts_fn=lambda: [make_attempt()],
        get_status_fn=lambda namespace, deployment: degraded_deployment(),
        finish_fn=lambda **kwargs: {"updated": True},
    )

    assert result["degraded"] == 1
    assert result["uncertain"] == 0
    assert result["results"][0]["outcome"] == "FAILED"
    assert result["results"][0]["reason_code"] == (
        "ROLLOUT_DEADLINE_EXCEEDED"
    )


def test_missing_target_metadata_retains_ambiguous_submission():
    def unexpected_status_call(namespace, deployment):
        raise AssertionError(
            "Status lookup should not run without target metadata"
        )

    result = reconcile_recovery_attempts(
        get_attempts_fn=lambda: [make_attempt(details={})],
        get_status_fn=unexpected_status_call,
    )

    assert result["uncertain"] == 0
    assert result["results"][0]["outcome"] == "IN_PROGRESS"
    assert result["results"][0]["reason_code"] == (
        "SUBMISSION_OUTCOME_UNRESOLVED"
    )


def test_kubernetes_read_failure_remains_uncertain():
    def fail_to_read(namespace, deployment):
        raise RuntimeError("Kubernetes API unavailable")

    result = reconcile_recovery_attempts(
        get_attempts_fn=lambda: [make_attempt()],
        get_status_fn=fail_to_read,
    )

    assert result["uncertain"] == 1
    assert result["results"][0]["outcome"] == "UNKNOWN"
    assert result["results"][0]["reason_code"] == (
        "INFRASTRUCTURE_STATUS_UNAVAILABLE"
    )


def test_healthy_deployment_without_restart_evidence_stays_active():
    result = reconcile_recovery_attempts(
        get_attempts_fn=lambda: [
            make_attempt(details={"namespace": "default", "deployment": "api"})
        ],
        get_status_fn=lambda namespace, deployment: healthy_deployment(),
    )

    assert result["uncertain"] == 0
    assert result["results"][0]["outcome"] == "IN_PROGRESS"
    assert result["results"][0]["reason_code"] == (
        "SUBMISSION_OUTCOME_UNRESOLVED"
    )


def test_empty_attempt_list_returns_zero_counts():
    result = reconcile_recovery_attempts(
        get_attempts_fn=lambda: [],
    )

    assert result == {
        "examined": 0,
        "healthy": 0,
        "degraded": 0,
        "uncertain": 0,
        "results": [],
    }
