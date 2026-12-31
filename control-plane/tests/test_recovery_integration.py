from datetime import UTC, datetime, timedelta
from threading import Event, Thread
from unittest.mock import patch

from cloudheal_control_plane.database import (
    claim_recovery_attempt,
    finish_recovery_attempt,
    observe_incident,
    get_unresolved_recovery_attempts,
    list_incident_history,
    resolve_uncertain_recovery_attempt,
    update_recovery_attempt_progress,
)
from cloudheal_control_plane.self_healing.recovery_reconciler import (
    reconcile_recovery_attempts,
)
from cloudheal_control_plane.self_healing.recovery_executor import execute_recovery
from cloudheal_control_plane.persistence import recovery_attempt_store
from cloudheal_engine.recovery.coordinator import coordinate_recovery
from cloudheal_engine.recovery.reconciler import (
    EXECUTOR_RECONCILIATION_GRACE_SECONDS,
)


def make_open_incident(resource_key):
    return observe_incident(
        resource_key=resource_key,
        classification="DEPLOYMENT_DEGRADED",
        evidence={"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
        observed_at="2026-10-29T00:00:00+00:00",
    )


def complete_status(marker):
    return {
        "desired_replicas": 2,
        "replicas": 2,
        "ready_replicas": 2,
        "available_replicas": 2,
        "updated_replicas": 2,
        "generation": 5,
        "observed_generation": 5,
        "template_restart_timestamp": marker,
        "conditions": [
            {
                "type": "Progressing",
                "status": "True",
                "reason": "NewReplicaSetAvailable",
            }
        ],
        "pods": [
            {"name": "api-1", "ready": True, "phase": "Running"},
            {"name": "api-2", "ready": True, "phase": "Running"},
        ],
    }


def preflight_status():
    return {
        "desired_replicas": 2,
        "replicas": 2,
        "ready_replicas": 1,
        "available_replicas": 1,
        "updated_replicas": 2,
        "generation": 4,
        "observed_generation": 4,
        "template_restart_timestamp": None,
        "conditions": [],
        "pods": [
            {"name": "api-1", "ready": True, "phase": "Running"},
            {"name": "api-2", "ready": False, "phase": "Pending"},
        ],
    }


def test_automatic_recovery_claim_persists_across_restart():
    incident = observe_incident(
        resource_key="kubernetes:deployment:default:test-api",
        classification="DEPLOYMENT_DEGRADED",
        evidence={"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
        observed_at="2026-10-29T00:00:00+00:00",
    )

    first = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={"trigger": "automatic"},
    )
    assert first["claimed"] is True

    # A second claim while the first is still active is blocked, simulating a
    # control-plane restart where the persisted attempt remains visible.
    second = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={"trigger": "automatic"},
    )
    assert second["claimed"] is False
    assert second["reason_code"] == "RECOVERY_ALREADY_ACTIVE"


def test_cooldown_blocks_second_recovery_attempt():
    incident = observe_incident(
        resource_key="kubernetes:deployment:default:cooldown-api",
        classification="DEPLOYMENT_DEGRADED",
        evidence={"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
        observed_at="2026-10-29T00:00:00+00:00",
    )

    first = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={"trigger": "automatic"},
        cooldown_seconds=100,
    )
    assert first["claimed"] is True

    finish_recovery_attempt(
        attempt_id=first["attempt_id"],
        status="SUCCEEDED",
        reason_code="DEPLOYMENT_HEALTHY_AFTER_RESTART",
    )

    second = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={"trigger": "automatic"},
        cooldown_seconds=100,
    )
    assert second["claimed"] is False
    assert second["reason_code"] == "RECOVERY_COOLDOWN_ACTIVE"


def test_execution_checkpoints_persist_in_existing_attempt_details():
    incident = observe_incident(
        resource_key="kubernetes:deployment:default:checkpoint-api",
        classification="DEPLOYMENT_DEGRADED",
        evidence={"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
        observed_at="2026-10-29T00:00:00+00:00",
    )
    attempt = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={"namespace": "default", "deployment": "checkpoint-api"},
    )

    result = update_recovery_attempt_progress(
        attempt_id=attempt["attempt_id"],
        stage="RESTART_PREPARED",
        details={
            "preflight": {"generation": 4},
            "restart_marker": "cloudheal-recovery-random-checkpoint-marker",
        },
    )

    assert result["updated"] is True
    unresolved = get_unresolved_recovery_attempts()
    persisted = next(
        item
        for item in unresolved
        if item["attempt_id"] == attempt["attempt_id"]
    )
    assert persisted["details"]["execution"] == {
        "preflight": {"generation": 4},
        "restart_marker": "cloudheal-recovery-random-checkpoint-marker",
        "stage": "RESTART_PREPARED",
    }


def test_unknown_finalization_preserves_submission_checkpoint():
    incident = make_open_incident(
        "kubernetes:deployment:default:unknown-checkpoint-api"
    )
    marker = "cloudheal-recovery-random-unknown-checkpoint"
    attempt = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={
            "execution_protocol": 3,
            "namespace": "default",
            "deployment": "unknown-checkpoint-api",
            "execution": {
                "stage": "INITIALIZING",
                "restart_marker": marker,
            },
        },
    )
    update_recovery_attempt_progress(
        attempt_id=attempt["attempt_id"],
        stage="RESTART_SUBMITTING",
        details={
            "preflight": {
                "generation": 4,
                "template_restart_timestamp": (
                    "cloudheal-recovery-before-unknown-checkpoint"
                ),
            },
            "submission_state": "SUBMITTING",
        },
    )

    finished = finish_recovery_attempt(
        attempt_id=attempt["attempt_id"],
        status="UNKNOWN",
        reason_code="RESTART_OUTCOME_UNCERTAIN",
        details={
            "namespace": "default",
            "deployment": "unknown-checkpoint-api",
            "execution": {
                "restart_marker": marker,
                "submission_state": "OUTCOME_UNCERTAIN",
            },
        },
    )

    persisted = next(
        item
        for item in get_unresolved_recovery_attempts()
        if item["attempt_id"] == attempt["attempt_id"]
    )
    assert finished["updated"] is True
    assert persisted["details"]["execution_protocol"] == 3
    assert persisted["details"]["execution"] == {
        "stage": "RESTART_SUBMITTING",
        "restart_marker": marker,
        "preflight": {
            "generation": 4,
            "template_restart_timestamp": (
                "cloudheal-recovery-before-unknown-checkpoint"
            ),
        },
        "submission_state": "OUTCOME_UNCERTAIN",
    }


def test_online_resolution_cannot_release_uncertain_submission():
    incident = make_open_incident(
        "kubernetes:deployment:default:blocked-resolution-api"
    )
    marker = "cloudheal-recovery-random-unresolved-marker"
    attempt = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={
            "execution_protocol": 3,
            "namespace": "default",
            "deployment": "blocked-resolution-api",
            "execution": {
                "stage": "INITIALIZING",
                "restart_marker": marker,
            },
        },
    )
    update_recovery_attempt_progress(
        attempt_id=attempt["attempt_id"],
        stage="RESTART_SUBMITTING",
        details={"submission_state": "SUBMITTING"},
    )
    finish_recovery_attempt(
        attempt_id=attempt["attempt_id"],
        status="UNKNOWN",
        reason_code="RESTART_OUTCOME_UNCERTAIN",
        details={
            "execution": {
                "submission_state": "OUTCOME_UNCERTAIN",
            },
        },
    )

    resolution = resolve_uncertain_recovery_attempt(
        attempt_id=attempt["attempt_id"],
        reason="The Kubernetes mutation is not yet observable.",
        actor_role="admin",
        client_ip="127.0.0.1",
        acknowledge_possible_duplicate=True,
    )
    replacement = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
    )

    assert resolution["updated"] is False
    assert resolution["reason_code"] == "SUBMISSION_OUTCOME_UNRESOLVED"
    assert replacement["claimed"] is False
    assert replacement["reason_code"] == "RECOVERY_ALREADY_ACTIVE"


def test_unknown_recovery_attempt_can_be_finalized_after_reconciliation():
    incident = observe_incident(
        resource_key="kubernetes:deployment:default:unknown-api",
        classification="DEPLOYMENT_DEGRADED",
        evidence={"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
        observed_at="2026-10-29T00:00:00+00:00",
    )
    attempt = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
    )
    finish_recovery_attempt(
        attempt_id=attempt["attempt_id"],
        status="UNKNOWN",
        reason_code="POST_RESTART_VERIFICATION_UNAVAILABLE",
    )

    finalized = finish_recovery_attempt(
        attempt_id=attempt["attempt_id"],
        status="SUCCEEDED",
        reason_code="DEPLOYMENT_CURRENTLY_HEALTHY",
    )

    assert finalized["updated"] is True
    assert finalized["status"] == "SUCCEEDED"


def test_restart_mutation_crash_is_reconciled_from_persisted_marker():
    incident = make_open_incident(
        "kubernetes:deployment:default:crash-window-api"
    )
    detection = {
        "namespace": "default",
        "deployment": "crash-window-api",
        "incident_detected": True,
        "incident": {
            "incident_id": incident["incident_id"],
            "status": "OPEN",
            "classification": "DEPLOYMENT_DEGRADED",
            "evidence": {"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
        },
    }
    current = preflight_status()

    def apply_restart_then_crash(namespace, deployment, *, restart_marker):
        current.update(complete_status(restart_marker))
        raise SystemExit("simulated process crash")

    try:
        execute_recovery(
            detection,
            restart_fn=apply_restart_then_crash,
            get_status_fn=lambda namespace, deployment: (
                preflight_status()
                if current["generation"] == 4
                else current
            ),
            recovery_store=recovery_attempt_store,
        )
    except SystemExit as exc:
        assert str(exc) == "simulated process crash"
    else:
        raise AssertionError("The simulated crash did not occur")

    unresolved = get_unresolved_recovery_attempts()
    attempt = next(
        item
        for item in unresolved
        if item["incident_id"] == incident["incident_id"]
    )
    assert attempt["details"]["execution"]["stage"] == "RESTART_SUBMITTING"
    marker = attempt["details"]["execution"]["restart_marker"]
    assert marker.startswith("cloudheal-recovery-")
    assert marker != f"cloudheal-recovery-{attempt['attempt_id']}"
    assert "restart_result" not in attempt["details"]["execution"]

    result = reconcile_recovery_attempts(
        get_status_fn=lambda namespace, deployment: current,
        now=datetime.fromisoformat(attempt["updated_at"])
        + timedelta(seconds=EXECUTOR_RECONCILIATION_GRACE_SECONDS + 1),
    )

    assert result["results"][0]["outcome"] == "SUCCEEDED"
    assert result["results"][0]["finalized"] is True
    assert not any(
        item["attempt_id"] == attempt["attempt_id"]
        for item in get_unresolved_recovery_attempts()
    )


def test_reconciliation_does_not_finalize_executor_before_first_checkpoint():
    incident = make_open_incident(
        "kubernetes:deployment:default:initialization-race-api"
    )
    detection = {
        "namespace": "default",
        "deployment": "initialization-race-api",
        "incident_detected": True,
        "incident": {
            "incident_id": incident["incident_id"],
            "status": "OPEN",
            "classification": "DEPLOYMENT_DEGRADED",
            "evidence": {"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
        },
    }
    claim_created = Event()
    continue_executor = Event()
    marker = None
    thread_result = {}
    thread_errors = []

    def pause_after_claim(detection, **kwargs):
        claim = coordinate_recovery(detection, **kwargs)
        claim_created.set()
        if not continue_executor.wait(timeout=5):
            raise TimeoutError("Executor test barrier was not released")
        return claim

    def restart(namespace, deployment, *, restart_marker):
        nonlocal marker
        marker = restart_marker
        return {"accepted": True, "restarted_at": restart_marker}

    status_calls = 0

    def get_status(namespace, deployment):
        nonlocal status_calls
        status_calls += 1
        if status_calls == 1:
            return preflight_status()
        return complete_status(marker)

    def run_executor():
        try:
            thread_result["result"] = execute_recovery(
                detection,
                restart_fn=restart,
                get_status_fn=get_status,
                recovery_store=recovery_attempt_store,
            )
        except BaseException as exc:
            thread_errors.append(exc)

    with patch(
        "cloudheal_control_plane.self_healing.recovery_executor.coordinate_recovery",
        side_effect=pause_after_claim,
    ):
        executor_thread = Thread(target=run_executor)
        executor_thread.start()
        try:
            assert claim_created.wait(timeout=5)
            attempt = next(
                item
                for item in get_unresolved_recovery_attempts()
                if item["incident_id"] == incident["incident_id"]
            )
            assert attempt["details"]["execution"]["stage"] == "INITIALIZING"

            reconciliation = reconcile_recovery_attempts(
                get_status_fn=lambda *_: (_ for _ in ()).throw(
                    AssertionError("A fresh executor must not be reconciled")
                ),
                now=datetime.fromisoformat(attempt["updated_at"])
                + timedelta(seconds=1),
            )

            assert reconciliation["results"][0]["outcome"] == "IN_PROGRESS"
            still_active = next(
                item
                for item in get_unresolved_recovery_attempts()
                if item["attempt_id"] == attempt["attempt_id"]
            )
            assert still_active["status"] == "IN_PROGRESS"
        finally:
            continue_executor.set()
            executor_thread.join(timeout=10)

    assert not executor_thread.is_alive()
    assert thread_errors == []
    assert thread_result["result"]["status"] == "SUCCEEDED"
    assert get_unresolved_recovery_attempts() == []


def test_stale_submitting_executor_retains_attempt_protection_until_resume():
    incident = make_open_incident(
        "kubernetes:deployment:default:stale-submission-api"
    )
    detection = {
        "namespace": "default",
        "deployment": "stale-submission-api",
        "incident_detected": True,
        "incident": {
            "incident_id": incident["incident_id"],
            "status": "OPEN",
            "classification": "DEPLOYMENT_DEGRADED",
            "evidence": {"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
        },
    }
    submitting_checkpoint = Event()
    resume_executor = Event()
    marker = None
    restart_calls = []
    thread_result = {}
    thread_errors = []

    def pause_after_submitting_checkpoint(*, attempt_id, stage, details):
        result = update_recovery_attempt_progress(
            attempt_id=attempt_id,
            stage=stage,
            details=details,
        )
        if stage == "RESTART_SUBMITTING":
            submitting_checkpoint.set()
            if not resume_executor.wait(timeout=5):
                raise TimeoutError("Executor test barrier was not released")
        return result

    def restart(namespace, deployment, *, restart_marker):
        nonlocal marker
        restart_calls.append((namespace, deployment, restart_marker))
        marker = restart_marker
        return {"accepted": True, "restarted_at": restart_marker}

    status_calls = 0

    def get_executor_status(namespace, deployment):
        nonlocal status_calls
        status_calls += 1
        if status_calls == 1:
            return preflight_status()
        return complete_status(marker)

    def run_executor():
        try:
            thread_result["result"] = execute_recovery(
                detection,
                restart_fn=restart,
                get_status_fn=get_executor_status,
                record_progress_fn=pause_after_submitting_checkpoint,
                recovery_store=recovery_attempt_store,
            )
        except BaseException as exc:
            thread_errors.append(exc)

    executor_thread = Thread(target=run_executor)
    executor_thread.start()
    try:
        assert submitting_checkpoint.wait(timeout=5)
        attempt = next(
            item
            for item in get_unresolved_recovery_attempts()
            if item["incident_id"] == incident["incident_id"]
        )
        stale_now = datetime.fromisoformat(attempt["updated_at"]) + timedelta(
            seconds=EXECUTOR_RECONCILIATION_GRACE_SECONDS + 1
        )

        reconciliation = reconcile_recovery_attempts(
            get_status_fn=lambda namespace, deployment: preflight_status(),
            now=stale_now,
        )
        assert reconciliation["results"][0]["outcome"] == "IN_PROGRESS"
        assert reconciliation["results"][0]["reason_code"] == (
            "SUBMISSION_OUTCOME_UNRESOLVED"
        )

        resolution = resolve_uncertain_recovery_attempt(
            attempt_id=attempt["attempt_id"],
            reason="Operator attempted to resolve a paused submission.",
            actor_role="admin",
            client_ip="127.0.0.1",
            acknowledge_possible_duplicate=True,
        )
        assert resolution["updated"] is False
        assert resolution["reason_code"] == "ATTEMPT_NOT_UNCERTAIN"

        second_claim = claim_recovery_attempt(
            incident_id=incident["incident_id"],
            action="RESTART_DEPLOYMENT",
        )
        assert second_claim["claimed"] is False
        assert second_claim["attempt_id"] == attempt["attempt_id"]
    finally:
        resume_executor.set()
        executor_thread.join(timeout=10)

    assert not executor_thread.is_alive()
    assert thread_errors == []
    assert thread_result["result"]["status"] == "SUCCEEDED"
    assert len(restart_calls) == 1


def test_transient_reconciliation_read_failure_is_retried():
    incident = make_open_incident(
        "kubernetes:deployment:default:retry-reconcile-api"
    )
    attempt = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={
            "execution_protocol": 3,
            "namespace": "default",
            "deployment": "retry-reconcile-api",
        },
    )
    marker = "cloudheal-recovery-random-reconcile-marker"
    update_recovery_attempt_progress(
        attempt_id=attempt["attempt_id"],
        stage="RESTART_SUBMITTING",
        details={
            "preflight": {"generation": 4},
            "restart_marker": marker,
        },
    )
    statuses = iter(
        [
            RuntimeError("temporary API read failure"),
            complete_status(marker),
        ]
    )

    def get_status(namespace, deployment):
        value = next(statuses)
        if isinstance(value, Exception):
            raise value
        return value

    updated = next(
        item
        for item in get_unresolved_recovery_attempts()
        if item["attempt_id"] == attempt["attempt_id"]
    )["updated_at"]
    stale_now = datetime.fromisoformat(updated) + timedelta(
        seconds=EXECUTOR_RECONCILIATION_GRACE_SECONDS + 1
    )
    first = reconcile_recovery_attempts(
        get_status_fn=get_status,
        now=stale_now,
    )
    persisted_attempt = next(
        item
        for item in get_unresolved_recovery_attempts()
        if item["attempt_id"] == attempt["attempt_id"]
    )
    second = reconcile_recovery_attempts(
        get_status_fn=get_status,
        now=stale_now + timedelta(seconds=1),
    )

    assert first["results"][0]["outcome"] == "IN_PROGRESS"
    assert persisted_attempt["status"] == "IN_PROGRESS"
    assert second["results"][0]["outcome"] == "SUCCEEDED"
    assert second["results"][0]["finalized"] is True


def test_uncertain_attempt_requires_explicit_audited_resolution():
    incident = make_open_incident(
        "kubernetes:deployment:default:operator-resolution-api"
    )
    attempt = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={
            "execution_protocol": 3,
            "execution": {
                "stage": "RESTART_ACCEPTED",
                "restart_marker": (
                    "cloudheal-recovery-confirmed-operator-resolution"
                ),
                "restart_result": {
                    "accepted": True,
                    "restarted_at": (
                        "cloudheal-recovery-confirmed-operator-resolution"
                    ),
                },
            },
        },
    )
    finish_recovery_attempt(
        attempt_id=attempt["attempt_id"],
        status="UNKNOWN",
        reason_code="RESTART_OUTCOME_UNCERTAIN",
    )
    blocked = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
    )
    assert blocked["claimed"] is False

    result = resolve_uncertain_recovery_attempt(
        attempt_id=attempt["attempt_id"],
        reason="Operator reviewed the cluster and accepts the risk.",
        actor_role="admin",
        client_ip="127.0.0.1",
        acknowledge_possible_duplicate=True,
    )
    resolved = next(
        item
        for item in list_incident_history()
        if item["incident_id"] == incident["incident_id"]
    )["recovery_attempts"][0]

    assert result["status"] == "RESOLVED_UNCERTAIN"
    assert resolved["details"]["operator_resolution"][
        "acknowledged_possible_duplicate"
    ] is True
    released = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
    )
    assert released["claimed"] is True
