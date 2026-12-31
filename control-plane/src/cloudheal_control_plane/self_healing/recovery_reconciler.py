"""Control Plane adapter for recovery-attempt reconciliation."""

from datetime import datetime
from typing import Any, Callable

from cloudheal_control_plane.database import (
    finish_recovery_attempt,
    get_unresolved_recovery_attempts,
)
from cloudheal_control_plane.providers.kubernetes.adapter import (
    get_deployment_status,
)
from cloudheal_engine.recovery.reconciler import (
    reconcile_recovery_attempts as _reconcile_recovery_attempts,
)


def reconcile_recovery_attempts(
    get_attempts_fn: Callable = get_unresolved_recovery_attempts,
    get_status_fn: Callable = get_deployment_status,
    finish_fn: Callable = finish_recovery_attempt,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Fetch unresolved attempts and delegate reconciliation to Engine."""

    attempts = get_attempts_fn()
    attempt_statuses = {
        attempt["attempt_id"]: attempt.get("status")
        for attempt in attempts
    }

    result = _reconcile_recovery_attempts(
        attempts=attempts,
        get_status_fn=get_status_fn,
        now=now,
    )
    for item in result["results"]:
        outcome = item["outcome"]
        attempt_id = item["attempt_id"]
        if outcome == "UNKNOWN" and attempt_statuses.get(attempt_id) == "UNKNOWN":
            continue
        if outcome not in {"SUCCEEDED", "FAILED", "UNKNOWN"}:
            continue
        try:
            finalized = finish_fn(
                attempt_id=attempt_id,
                status=outcome,
                reason_code=item["reason_code"],
                details={
                    "reconciliation": {
                        "reason_code": item["reason_code"],
                        "evidence": item.get("evidence"),
                    }
                },
            )
        except Exception as exc:
            finalized = {"updated": False}
            item["persistence_error_type"] = type(exc).__name__
        if not isinstance(finalized, dict) or not finalized.get("updated"):
            persisted_status = (
                finalized.get("status")
                if isinstance(finalized, dict)
                else None
            )
            if persisted_status in {
                "SUCCEEDED",
                "FAILED",
                "UNKNOWN",
                "RESOLVED_UNCERTAIN",
            }:
                previous_bucket = (
                    "healthy"
                    if outcome == "SUCCEEDED"
                    else "degraded"
                    if outcome == "FAILED"
                    else "uncertain"
                )
                current_bucket = (
                    "healthy"
                    if persisted_status == "SUCCEEDED"
                    else "degraded"
                    if persisted_status == "FAILED"
                    else "uncertain"
                )
                if previous_bucket != current_bucket:
                    result[previous_bucket] -= 1
                    result[current_bucket] += 1
                item["outcome"] = persisted_status
                item["reason_code"] = (
                    finalized.get("reason_code")
                    or "RECOVERY_ALREADY_FINALIZED"
                )
                item["finalized"] = True
            else:
                if outcome != "UNKNOWN":
                    result["healthy" if outcome == "SUCCEEDED" else "degraded"] -= 1
                    result["uncertain"] += 1
                    item["outcome"] = "UNKNOWN"
                    item["reason_code"] = "RECONCILIATION_PERSISTENCE_FAILED"
                item["persistence_error"] = (
                    finalized.get("reason_code")
                    if isinstance(finalized, dict)
                    else "FINALIZER_RETURNED_INVALID_RESULT"
                )
        else:
            if outcome == "UNKNOWN":
                item["persisted"] = True
            else:
                item["finalized"] = True
    return result
