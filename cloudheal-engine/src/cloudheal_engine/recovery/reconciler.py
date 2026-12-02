"""Deterministic reconciliation of unresolved recovery attempts."""

from typing import Any, Callable


def reconcile_recovery_attempts(
    attempts: list[dict[str, Any]],
    get_status_fn: Callable[[str, str], dict[str, Any]],
) -> dict[str, Any]:
    """Classify unresolved recovery attempts using current deployment health.

    This function does not finalize attempts or modify persistence.
    Infrastructure status retrieval is provided by the caller.
    """

    summary = {
        "examined": len(attempts),
        "healthy": 0,
        "degraded": 0,
        "uncertain": 0,
        "results": [],
    }

    for attempt in attempts:
        details = attempt.get("details", {})
        namespace = details.get("namespace")
        deployment_name = details.get("deployment")

        if not namespace or not deployment_name:
            outcome = "UNKNOWN"
            reason_code = "TARGET_METADATA_MISSING"
            summary["uncertain"] += 1
        else:
            try:
                deployment = get_status_fn(namespace, deployment_name)
                desired = deployment["desired_replicas"]
                ready = deployment["ready_replicas"]
                available = deployment["available_replicas"]
                pods = deployment["pods"]

                healthy = (
                    desired > 0
                    and bool(pods)
                    and ready >= desired
                    and available >= desired
                    and all(
                        pod["ready"] and pod["phase"] == "Running"
                        for pod in pods
                    )
                )

                if healthy:
                    outcome = "HEALTHY"
                    reason_code = "DEPLOYMENT_CURRENTLY_HEALTHY"
                    summary["healthy"] += 1
                else:
                    outcome = "DEGRADED"
                    reason_code = "DEPLOYMENT_STILL_DEGRADED"
                    summary["degraded"] += 1

            except Exception:
                outcome = "UNKNOWN"
                reason_code = "INFRASTRUCTURE_STATUS_UNAVAILABLE"
                summary["uncertain"] += 1

        summary["results"].append(
            {
                "attempt_id": attempt["attempt_id"],
                "outcome": outcome,
                "reason_code": reason_code,
            }
        )

    return summary
