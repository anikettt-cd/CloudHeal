from cloudheal_engine.recovery.executor import execute_recovery


DETECTION = {
    "namespace": "production",
    "deployment": "api",
    "incident": {
        "incident_id": 101,
        "status": "OPEN",
        "classification": "DEPLOYMENT_DEGRADED",
        "evidence": {"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
    },
}


HEALTHY_STATUS = {
    "desired_replicas": 2,
    "ready_replicas": 2,
    "available_replicas": 2,
    "pods": [
        {"name": "api-1", "ready": True, "phase": "Running"},
        {"name": "api-2", "ready": True, "phase": "Running"},
    ],
}

RESTARTED_AT = "cloudheal-recovery-501"
PRE_RESTART_STATUS = {
    **HEALTHY_STATUS,
    "generation": 4,
    "observed_generation": 4,
    "replicas": 2,
    "updated_replicas": 2,
    "template_restart_timestamp": None,
    "conditions": [
        {
            "type": "Progressing",
            "status": "True",
            "reason": "NewReplicaSetAvailable",
        }
    ],
}
POST_RESTART_HEALTHY_STATUS = {
    **HEALTHY_STATUS,
    "generation": 5,
    "observed_generation": 5,
    "replicas": 2,
    "updated_replicas": 2,
    "template_restart_timestamp": RESTARTED_AT,
    "conditions": [
        {
            "type": "Progressing",
            "status": "True",
            "reason": "NewReplicaSetAvailable",
        }
    ],
}

DEGRADED_STATUS = {
    "desired_replicas": 2,
    "ready_replicas": 1,
    "available_replicas": 1,
    "pods": [
        {"name": "api-1", "ready": True, "phase": "Running"},
        {"name": "api-2", "ready": False, "phase": "Pending"},
    ],
}
POST_RESTART_DEGRADED_STATUS = {
    **DEGRADED_STATUS,
    "generation": 5,
    "observed_generation": 5,
    "replicas": 2,
    "updated_replicas": 2,
    "template_restart_timestamp": RESTARTED_AT,
    "conditions": [
        {
            "type": "Progressing",
            "status": "False",
            "reason": "ProgressDeadlineExceeded",
        }
    ],
}


class FakeRecoveryStore:
    pass


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def accepted_coordinator(detection, **kwargs):
    return {
        "accepted": True,
        "stage": "CLAIMED",
        "reason_code": "RECOVERY_ATTEMPT_CLAIMED",
        "attempt_id": 501,
        "incident_id": 101,
        "action": "RESTART_DEPLOYMENT",
        "status": "IN_PROGRESS",
        "execution_started": False,
        "restart_marker": RESTARTED_AT,
    }


def rejected_coordinator(detection, **kwargs):
    return {
        "accepted": False,
        "stage": "POLICY",
        "reason_code": "KUBERNETES_RECOVERY_IN_PROGRESS",
    }


def execute_with(
    *,
    get_status_fn,
    restart_fn=None,
    finish_fn=lambda **kwargs: {
        "updated": True,
        "status": kwargs["status"],
        "reason_code": kwargs["reason_code"],
    },
    coordinator_fn=accepted_coordinator,
    rollout_fn=lambda status: False,
    record_progress_fn=None,
    clock=None,
    timeout=10.0,
    poll_interval=2.0,
):
    clock = clock or FakeClock()
    if restart_fn is None:
        restart_fn = lambda namespace, deployment, *, restart_marker: {
            "accepted": True,
            "restarted_at": restart_marker,
        }
    if record_progress_fn is None:
        record_progress_fn = lambda **kwargs: {"updated": True}

    return execute_recovery(
        detection=DETECTION,
        restart_fn=restart_fn,
        get_status_fn=get_status_fn,
        finish_fn=finish_fn,
        record_progress_fn=record_progress_fn,
        is_rollout_in_progress_fn=rollout_fn,
        recovery_store=FakeRecoveryStore(),
        coordinate_recovery_fn=coordinator_fn,
        verification_timeout_seconds=timeout,
        poll_interval_seconds=poll_interval,
        sleep_fn=clock.sleep,
        monotonic_fn=clock.monotonic,
    )


def test_preflight_rollout_is_forwarded_to_coordinator():
    coordinator_calls = []

    def coordinator(detection, **kwargs):
        coordinator_calls.append(kwargs)
        return rejected_coordinator(detection)

    result = execute_with(
        get_status_fn=lambda namespace, deployment: HEALTHY_STATUS,
        coordinator_fn=coordinator,
        rollout_fn=lambda status: True,
    )

    assert result["accepted"] is False
    assert result["reason_code"] == "KUBERNETES_RECOVERY_IN_PROGRESS"
    assert coordinator_calls[0]["kubernetes_recovery_in_progress"] is True


def test_preflight_status_error_returns_dependency_failure_without_claiming():
    coordinator_calls = []

    def get_status(namespace, deployment):
        raise RuntimeError("Kubernetes API unavailable")

    def coordinator(detection, **kwargs):
        coordinator_calls.append(kwargs)
        return rejected_coordinator(detection)

    result = execute_with(
        get_status_fn=get_status,
        coordinator_fn=coordinator,
    )

    assert result["accepted"] is False
    assert result["stage"] == "PREFLIGHT"
    assert result["reason_code"] == "KUBERNETES_STATUS_UNAVAILABLE"
    assert result["error_type"] == "RuntimeError"
    assert coordinator_calls == []


def test_rejected_claim_does_not_execute_or_finalize_recovery():
    restart_calls = []
    finish_calls = []

    result = execute_with(
        get_status_fn=lambda namespace, deployment: HEALTHY_STATUS,
        restart_fn=lambda *args: restart_calls.append(args),
        finish_fn=lambda **kwargs: finish_calls.append(kwargs),
        coordinator_fn=rejected_coordinator,
    )

    assert result["accepted"] is False
    assert restart_calls == []
    assert finish_calls == []


def test_missing_persisted_marker_prevents_kubernetes_mutation():
    restart_calls = []
    finish_calls = []

    def coordinator(detection, **kwargs):
        return {
            **accepted_coordinator(detection),
            "restart_marker": None,
        }

    result = execute_with(
        get_status_fn=lambda namespace, deployment: PRE_RESTART_STATUS,
        restart_fn=lambda *args, **kwargs: restart_calls.append(args),
        finish_fn=lambda **kwargs: finish_calls.append(kwargs)
        or {
            "updated": True,
            "status": kwargs["status"],
            "reason_code": kwargs["reason_code"],
        },
        coordinator_fn=coordinator,
    )

    assert result["status"] == "FAILED"
    assert result["reason_code"] == "PERSISTED_RESTART_MARKER_INVALID"
    assert restart_calls == []
    assert finish_calls[0]["status"] == "FAILED"


def test_restart_is_not_executed_when_intent_checkpoint_fails():
    restart_calls = []
    finish_calls = []

    result = execute_with(
        get_status_fn=lambda namespace, deployment: PRE_RESTART_STATUS,
        restart_fn=lambda *args: restart_calls.append(args),
        finish_fn=lambda **kwargs: finish_calls.append(kwargs)
        or {
            "updated": True,
            "status": kwargs["status"],
            "reason_code": kwargs["reason_code"],
        },
        record_progress_fn=lambda **kwargs: {"updated": False},
    )

    assert result["status"] == "FAILED"
    assert result["reason_code"] == "EXECUTION_INTENT_PERSISTENCE_FAILED"
    assert restart_calls == []
    assert finish_calls[0]["status"] == "FAILED"


def test_restart_exception_finishes_attempt_as_unknown():
    finish_calls = []

    def restart(namespace, deployment, *, restart_marker):
        raise RuntimeError("Restart request failed")

    result = execute_with(
        get_status_fn=lambda namespace, deployment: HEALTHY_STATUS,
        restart_fn=restart,
        finish_fn=lambda **kwargs: finish_calls.append(kwargs)
        or {
            "updated": True,
            "status": kwargs["status"],
            "reason_code": kwargs["reason_code"],
        },
    )

    assert result["status"] == "UNKNOWN"
    assert result["stage"] == "EXECUTION"
    assert result["reason_code"] == "RESTART_OUTCOME_UNCERTAIN"
    assert result["execution_started"] is False
    assert finish_calls[0]["status"] == "UNKNOWN"
    assert finish_calls[0]["reason_code"] == "RESTART_OUTCOME_UNCERTAIN"


def test_healthy_deployment_finishes_attempt_as_succeeded():
    finish_calls = []
    restart_calls = []

    status_results = iter([PRE_RESTART_STATUS, POST_RESTART_HEALTHY_STATUS])
    result = execute_with(
        get_status_fn=lambda namespace, deployment: next(status_results),
        restart_fn=lambda *args, **kwargs: restart_calls.append(args) or {
            "accepted": True,
            "restarted_at": kwargs["restart_marker"],
        },
        finish_fn=lambda **kwargs: finish_calls.append(kwargs)
        or {
            "updated": True,
            "status": kwargs["status"],
            "reason_code": kwargs["reason_code"],
        },
    )

    assert result["status"] == "SUCCEEDED"
    assert result["stage"] == "VERIFICATION"
    assert result["reason_code"] == "DEPLOYMENT_HEALTHY_AFTER_RESTART"
    assert len(restart_calls) == 1
    assert finish_calls[0]["status"] == "SUCCEEDED"


def test_surge_with_old_replicas_does_not_finish_successfully():
    status = {
        **POST_RESTART_HEALTHY_STATUS,
        "replicas": 3,
    }
    results = iter([PRE_RESTART_STATUS, status])
    result = execute_with(
        get_status_fn=lambda namespace, deployment: next(results),
        timeout=0,
    )

    assert result["status"] == "UNKNOWN"
    assert result["reason_code"] == "ROLLOUT_NOT_COMPLETE"


def test_zero_replica_rollout_can_complete_without_pods():
    preflight = {
        **PRE_RESTART_STATUS,
        "desired_replicas": 0,
        "replicas": 0,
        "ready_replicas": 0,
        "available_replicas": 0,
        "updated_replicas": 0,
        "pods": [],
    }
    completed = {
        **POST_RESTART_HEALTHY_STATUS,
        "desired_replicas": 0,
        "replicas": 0,
        "ready_replicas": 0,
        "available_replicas": 0,
        "updated_replicas": 0,
        "pods": [],
    }
    results = iter([preflight, completed])
    result = execute_with(
        get_status_fn=lambda namespace, deployment: next(results),
    )

    assert result["status"] == "SUCCEEDED"


def test_terminating_pod_snapshot_does_not_fail_completed_rollout():
    completed = {
        **POST_RESTART_HEALTHY_STATUS,
        "pods": [
            {**pod, "ready": False, "terminating": True}
            for pod in POST_RESTART_HEALTHY_STATUS["pods"]
        ],
    }
    results = iter([PRE_RESTART_STATUS, completed])

    result = execute_with(
        get_status_fn=lambda namespace, deployment: next(results),
        timeout=0,
    )

    assert result["status"] == "UNKNOWN"
    assert result["reason_code"] == "POD_SNAPSHOT_INCOMPLETE"


def test_incomplete_observed_generation_is_not_success():
    status = {
        **POST_RESTART_HEALTHY_STATUS,
        "observed_generation": 4,
    }
    results = iter([PRE_RESTART_STATUS, status])
    result = execute_with(
        get_status_fn=lambda namespace, deployment: next(results),
        timeout=0,
    )

    assert result["status"] == "UNKNOWN"
    assert result["reason_code"] == "ROLLOUT_NOT_COMPLETE"


def test_persistence_conflict_returns_authoritative_terminal_status():
    status_results = iter([PRE_RESTART_STATUS, POST_RESTART_HEALTHY_STATUS])
    result = execute_with(
        get_status_fn=lambda namespace, deployment: next(status_results),
        finish_fn=lambda **kwargs: {
            "updated": False,
            "status": "FAILED",
            "current_reason_code": "OPERATOR_FINALIZED_ATTEMPT",
        },
    )

    assert result["status"] == "FAILED"
    assert result["reason_code"] == "OPERATOR_FINALIZED_ATTEMPT"
    assert result["persistence_conflict"] is True


def test_post_restart_verification_error_finishes_attempt_as_unknown():
    status_calls = []
    finish_calls = []

    def get_status(namespace, deployment):
        status_calls.append((namespace, deployment))
        if len(status_calls) == 1:
            return PRE_RESTART_STATUS
        raise RuntimeError("Kubernetes API unavailable")

    result = execute_with(
        get_status_fn=get_status,
        finish_fn=lambda **kwargs: finish_calls.append(kwargs)
        or {
            "updated": True,
            "status": kwargs["status"],
            "reason_code": kwargs["reason_code"],
        },
    )

    assert result["status"] == "UNKNOWN"
    assert result["reason_code"] == "POST_RESTART_VERIFICATION_UNAVAILABLE"
    assert finish_calls[0]["status"] == "UNKNOWN"


def test_degraded_deployment_times_out_and_finishes_as_failed():
    clock = FakeClock()
    status_calls = []
    finish_calls = []

    def get_status(namespace, deployment):
        status_calls.append((namespace, deployment))
        if len(status_calls) == 1:
            return PRE_RESTART_STATUS
        return POST_RESTART_DEGRADED_STATUS

    result = execute_with(
        get_status_fn=get_status,
        finish_fn=lambda **kwargs: finish_calls.append(kwargs)
        or {
            "updated": True,
            "status": kwargs["status"],
            "reason_code": kwargs["reason_code"],
        },
        clock=clock,
        timeout=5.0,
        poll_interval=2.0,
    )

    assert result["status"] == "FAILED"
    assert result["reason_code"] == "ROLLOUT_DEADLINE_EXCEEDED"
    assert clock.now == 5.0
    assert len(status_calls) == 5
    assert finish_calls[0]["status"] == "FAILED"
