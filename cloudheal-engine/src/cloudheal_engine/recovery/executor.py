"""Orchestrate approved recovery execution and outcome verification."""

import time
from typing import Any, Callable

from cloudheal_engine.recovery.coordinator import coordinate_recovery
from cloudheal_engine.recovery.ports import RecoveryAttemptStore


def execute_recovery(
    detection: dict[str, Any],
    trigger: str = "manual",
    *,
    restart_fn: Callable,
    get_status_fn: Callable,
    finish_fn: Callable,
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
    try:
        preflight_status = get_status_fn(namespace, deployment)
        kubernetes_recovery_in_progress = bool(
            is_rollout_in_progress_fn(preflight_status)
        )
    except Exception:
        kubernetes_recovery_in_progress = True

    claim = coordinate_recovery_fn(
        detection,
        recovery_store=recovery_store,
        trigger=trigger,
        capacity_available=capacity_available,
        capacity_required=capacity_required,
        kubernetes_recovery_in_progress=kubernetes_recovery_in_progress,
    )

    if not claim["accepted"]:
        return claim

    attempt_id = claim["attempt_id"]
    started_at = monotonic_fn()

    try:
        restart_result = restart_fn(namespace, deployment)
        claim["execution_started"] = True
    except Exception:
        claim["execution_started"] = False
        finish_fn(
            attempt_id=attempt_id,
            status="UNKNOWN",
            reason_code="RESTART_OUTCOME_UNCERTAIN",
            details={
                "namespace": namespace,
                "deployment": deployment,
            },
        )
        return {
            **claim,
            "stage": "EXECUTION",
            "status": "UNKNOWN",
            "reason_code": "RESTART_OUTCOME_UNCERTAIN",
        }

    current = None
    healthy = False
    verification_error = False
    deadline = monotonic_fn() + max(0.0, verification_timeout_seconds)

    while True:
        try:
            current = get_status_fn(namespace, deployment)
            desired = current["desired_replicas"]
            ready = current["ready_replicas"]
            available = current["available_replicas"]
            pods = current["pods"]

            healthy = (
                desired > 0
                and ready >= desired
                and available >= desired
                and bool(pods)
                and all(
                    pod["ready"] and pod["phase"] == "Running"
                    for pod in pods
                )
            )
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
    else:
        outcome = "FAILED"
        reason_code = "DEPLOYMENT_STILL_DEGRADED"

    finish_result = finish_fn(
        attempt_id=attempt_id,
        status=outcome,
        reason_code=reason_code,
        details={
            "namespace": namespace,
            "deployment": deployment,
            "restart_result": restart_result,
            "verification": current,
            "duration_seconds": monotonic_fn() - started_at,
        },
    )

    return {
        **claim,
        "stage": "VERIFICATION",
        "status": outcome,
        "reason_code": reason_code,
        "finish_result": finish_result,
    }
