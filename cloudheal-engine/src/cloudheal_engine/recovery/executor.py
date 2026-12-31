"""Orchestrate approved recovery execution and outcome verification."""

import time
from typing import Any, Callable

from cloudheal_engine.recovery.coordinator import coordinate_recovery
from cloudheal_engine.recovery.ports import RecoveryAttemptStore
from cloudheal_engine.recovery.verification import (
    deployment_ready,
    deployment_pod_snapshot_incomplete,
    deployment_rollout_complete,
    deployment_rollout_failed,
    restart_mutation_observed,
)


_TERMINAL_RECOVERY_STATUSES = {
    "SUCCEEDED",
    "FAILED",
    "UNKNOWN",
    "RESOLVED_UNCERTAIN",
}


def _persist_outcome(
    finish_fn: Callable,
    *,
    attempt_id: int,
    status: str,
    reason_code: str,
    details: dict[str, Any],
) -> dict[str, Any]:
    result = finish_fn(
        attempt_id=attempt_id,
        status=status,
        reason_code=reason_code,
        details=details,
    )
    if isinstance(result, dict) and result.get("updated") is True:
        return {
            "status": result.get("status", status),
            "reason_code": result.get("reason_code", reason_code),
            "finish_result": result,
        }
    if (
        isinstance(result, dict)
        and result.get("status") in _TERMINAL_RECOVERY_STATUSES
    ):
        return {
            "status": result["status"],
            "reason_code": result.get("current_reason_code")
            or result.get("reason_code")
            or "RECOVERY_ALREADY_FINALIZED",
            "finish_result": result,
            "persistence_conflict": True,
        }
    return {
        "status": "UNKNOWN",
        "reason_code": "FINAL_OUTCOME_PERSISTENCE_UNCONFIRMED",
        "finish_result": result,
        "persistence_conflict": True,
    }


def execute_recovery(
    detection: dict[str, Any],
    trigger: str = "manual",
    *,
    restart_fn: Callable,
    get_status_fn: Callable,
    finish_fn: Callable,
    record_progress_fn: Callable | None = None,
    is_rollout_in_progress_fn: Callable,
    recovery_store: RecoveryAttemptStore,
    coordinate_recovery_fn: Callable = coordinate_recovery,
    verification_timeout_seconds: float = 30.0,
    poll_interval_seconds: float = 2.0,
    sleep_fn: Callable = time.sleep,
    monotonic_fn: Callable = time.monotonic,
    capacity_available: bool | None = None,
    capacity_required: bool = False,
) -> dict[str, Any]:
    """Claim, execute, verify, and persist one approved recovery attempt."""

    namespace = detection["namespace"]
    deployment = detection["deployment"]

    # Avoid conflicting with a Kubernetes rollout already in progress.
    # Treat an unavailable preflight status conservatively.
    kubernetes_recovery_in_progress = False
    preflight_status = None
    preflight_error_type = None
    try:
        preflight_status = get_status_fn(namespace, deployment)
        kubernetes_recovery_in_progress = bool(
            is_rollout_in_progress_fn(preflight_status)
        )
    except Exception as exc:
        kubernetes_recovery_in_progress = True
        preflight_error_type = type(exc).__name__

    preflight_details = {
        "generation": (
            preflight_status.get("generation")
            if isinstance(preflight_status, dict)
            else None
        ),
        "template_restart_timestamp": (
            preflight_status.get("template_restart_timestamp")
            if isinstance(preflight_status, dict)
            else None
        ),
        "desired_replicas": (
            preflight_status.get("desired_replicas")
            if isinstance(preflight_status, dict)
            else None
        ),
    }

    if preflight_error_type is not None:
        return {
            "accepted": False,
            "stage": "PREFLIGHT",
            "reason_code": "KUBERNETES_STATUS_UNAVAILABLE",
            "error_type": preflight_error_type,
        }

    claim = coordinate_recovery_fn(
        detection,
        recovery_store=recovery_store,
        trigger=trigger,
        capacity_available=capacity_available,
        capacity_required=capacity_required,
        kubernetes_recovery_in_progress=kubernetes_recovery_in_progress,
        preflight_restart_marker=preflight_details[
            "template_restart_timestamp"
        ],
    )

    if not claim["accepted"]:
        return claim

    attempt_id = claim["attempt_id"]
    started_at = monotonic_fn()
    restart_marker = claim.get("restart_marker")
    execution_details = {"preflight": preflight_details}
    marker_is_persisted = (
        isinstance(restart_marker, str)
        and bool(restart_marker)
        and restart_marker
        != preflight_details["template_restart_timestamp"]
    )
    if marker_is_persisted:
        execution_details["restart_marker"] = restart_marker

    def persist_outcome(status: str, reason_code: str) -> dict[str, Any]:
        persisted = _persist_outcome(
            finish_fn,
            attempt_id=attempt_id,
            status=status,
            reason_code=reason_code,
            details={
                "namespace": namespace,
                "deployment": deployment,
                "execution": execution_details,
            },
        )
        return {**claim, **persisted}

    if not marker_is_persisted:
        result = persist_outcome(
            "FAILED",
            "PERSISTED_RESTART_MARKER_INVALID",
        )
        return {
            **result,
            "stage": "CLAIM",
            "execution_started": False,
        }

    if record_progress_fn is None:
        result = persist_outcome(
            "FAILED",
            "EXECUTION_CHECKPOINT_UNAVAILABLE",
        )
        return {
            **result,
            "stage": "EXECUTION",
            "execution_started": False,
        }

    try:
        progress_result = record_progress_fn(
            attempt_id=attempt_id,
            stage="RESTART_PREPARED",
            details=execution_details,
        )
        if not isinstance(progress_result, dict) or not progress_result.get(
            "updated"
        ):
            raise RuntimeError("Recovery intent could not be persisted")
    except Exception:
        result = persist_outcome(
            "FAILED",
            "EXECUTION_INTENT_PERSISTENCE_FAILED",
        )
        return {
            **result,
            "stage": "EXECUTION",
            "execution_started": False,
        }

    try:
        progress_result = record_progress_fn(
            attempt_id=attempt_id,
            stage="RESTART_SUBMITTING",
            details={"submission_state": "SUBMITTING"},
        )
        if not isinstance(progress_result, dict) or not progress_result.get(
            "updated"
        ):
            raise RuntimeError("Recovery submission checkpoint could not be persisted")
    except Exception:
        result = persist_outcome(
            "FAILED",
            "SUBMISSION_CHECKPOINT_PERSISTENCE_FAILED",
        )
        return {
            **result,
            "stage": "EXECUTION",
            "execution_started": False,
        }

    try:
        restart_result = restart_fn(
            namespace,
            deployment,
            restart_marker=restart_marker,
        )
        claim["execution_started"] = True
    except Exception:
        claim["execution_started"] = False
        execution_details["submission_state"] = "OUTCOME_UNCERTAIN"
        result = persist_outcome("UNKNOWN", "RESTART_OUTCOME_UNCERTAIN")
        return {
            **result,
            "stage": "EXECUTION",
        }

    restart_details = {
        "accepted": bool(
            isinstance(restart_result, dict)
            and restart_result.get("accepted")
            and restart_result.get("restarted_at") == restart_marker
        ),
        "restarted_at": restart_marker,
    }
    execution_details["restart_result"] = restart_details
    progress_persistence_warning = False
    try:
        progress_result = record_progress_fn(
            attempt_id=attempt_id,
            stage="RESTART_ACCEPTED",
            details={"restart_result": restart_details},
        )
        if not isinstance(progress_result, dict) or not progress_result.get(
            "updated"
        ):
            raise RuntimeError("Restart result could not be persisted")
    except Exception:
        progress_persistence_warning = True

    current = None
    healthy = False
    mutation_observed = False
    rollout_complete = False
    verification_error = False
    deadline = monotonic_fn() + max(0.0, verification_timeout_seconds)

    while True:
        try:
            current = get_status_fn(namespace, deployment)
            mutation_observed = restart_mutation_observed(
                preflight_details,
                restart_marker,
                current,
            )
            rollout_complete = deployment_rollout_complete(
                preflight_details,
                restart_marker,
                current,
            )
            healthy = rollout_complete and deployment_ready(current)
        except Exception:
            verification_error = True
            current = None
            break

        if healthy or monotonic_fn() >= deadline:
            break

        sleep_fn(
            min(
                max(0.0, poll_interval_seconds),
                max(0.0, deadline - monotonic_fn()),
            )
        )

    if healthy:
        outcome = "SUCCEEDED"
        reason_code = "DEPLOYMENT_HEALTHY_AFTER_RESTART"
    elif current is None or verification_error:
        outcome = "UNKNOWN"
        reason_code = "POST_RESTART_VERIFICATION_UNAVAILABLE"
    elif not mutation_observed:
        outcome = "UNKNOWN"
        reason_code = "RESTART_MUTATION_NOT_OBSERVED"
    elif deployment_rollout_failed(current):
        outcome = "FAILED"
        reason_code = "ROLLOUT_DEADLINE_EXCEEDED"
    elif not rollout_complete:
        outcome = "UNKNOWN"
        reason_code = "ROLLOUT_NOT_COMPLETE"
    elif deployment_pod_snapshot_incomplete(current):
        outcome = "UNKNOWN"
        reason_code = "POD_SNAPSHOT_INCOMPLETE"
    else:
        outcome = "FAILED"
        reason_code = "DEPLOYMENT_STILL_DEGRADED"

    execution_details.update(
        {
            "verification": current,
            "duration_seconds": monotonic_fn() - started_at,
        }
    )
    persisted = _persist_outcome(
        finish_fn,
        attempt_id=attempt_id,
        status=outcome,
        reason_code=reason_code,
        details={
            "namespace": namespace,
            "deployment": deployment,
            "execution": execution_details,
        },
    )

    result = {
        **claim,
        "stage": "VERIFICATION",
        **persisted,
    }
    if progress_persistence_warning:
        result["progress_persistence_warning"] = True
    return result
