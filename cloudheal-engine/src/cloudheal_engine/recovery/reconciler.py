"""Deterministic reconciliation of unresolved recovery attempts."""

from datetime import UTC, datetime
from typing import Any, Callable

from cloudheal_engine.recovery.verification import (
    deployment_ready,
    deployment_pod_snapshot_incomplete,
    deployment_rollout_failed,
    deployment_rollout_complete,
    restart_mutation_observed,
)

# Exceeds the bounded Kubernetes request and rollout-verification windows.
EXECUTOR_RECONCILIATION_GRACE_SECONDS = 120


def _executor_is_within_reconciliation_grace(
    attempt: dict[str, Any],
    now: datetime,
) -> bool:
    if attempt.get("status") != "IN_PROGRESS":
        return False

    updated_at = attempt.get("updated_at")
    if not isinstance(updated_at, str):
        return True

    try:
        last_progress = datetime.fromisoformat(updated_at)
    except ValueError:
        return True

    if last_progress.tzinfo is None:
        last_progress = last_progress.replace(tzinfo=UTC)
    return (
        now - last_progress
    ).total_seconds() < EXECUTOR_RECONCILIATION_GRACE_SECONDS


def reconcile_recovery_attempts(
    attempts: list[dict[str, Any]],
    get_status_fn: Callable[[str, str], dict[str, Any]],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Classify unresolved attempts only when the intended rollout is proven.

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
    current_time = now or datetime.now(UTC)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=UTC)

    for attempt in attempts:
        if _executor_is_within_reconciliation_grace(attempt, current_time):
            summary["results"].append(
                {
                    "attempt_id": attempt["attempt_id"],
                    "outcome": "IN_PROGRESS",
                    "reason_code": "EXECUTOR_RECONCILIATION_GRACE",
                }
            )
            continue

        details = attempt.get("details", {})
        if not isinstance(details, dict):
            details = {}
        execution = details.get("execution", {})
        if not isinstance(execution, dict):
            execution = {}
        preflight = execution.get("preflight", {})
        restart_result = execution.get("restart_result", {})
        if not isinstance(preflight, dict):
            preflight = {}
        if not isinstance(restart_result, dict):
            restart_result = {}
        execution_protocol = details.get("execution_protocol")
        execution_stage = execution.get("stage")
        submission_may_be_active = (
            attempt.get("status") == "IN_PROGRESS"
            and (
                (
                    execution_protocol in {2, 3}
                    and execution_stage
                    not in {
                        None,
                        "INITIALIZING",
                        "RESTART_PREPARED",
                        "RESTART_ACCEPTED",
                    }
                )
                or (
                    execution_protocol not in {2, 3}
                    and restart_result.get("accepted") is not True
                )
            )
        )
        namespace = details.get("namespace")
        deployment_name = details.get("deployment")

        if not namespace or not deployment_name:
            if submission_may_be_active:
                outcome = "IN_PROGRESS"
                reason_code = "SUBMISSION_OUTCOME_UNRESOLVED"
            else:
                outcome = "UNKNOWN"
                reason_code = "TARGET_METADATA_MISSING"
                summary["uncertain"] += 1
        else:
            try:
                if execution_protocol in {2, 3} and execution_stage in {
                    None,
                    "INITIALIZING",
                    "RESTART_PREPARED",
                }:
                    outcome = "FAILED"
                    reason_code = "RESTART_NOT_SUBMITTED"
                    summary["degraded"] += 1
                    summary["results"].append(
                        {
                            "attempt_id": attempt["attempt_id"],
                            "outcome": outcome,
                            "reason_code": reason_code,
                            "evidence": {
                                "execution_stage": execution_stage,
                                "execution_protocol": execution_protocol,
                            },
                        }
                    )
                    continue

                if execution_protocol == 3:
                    restart_marker = execution.get("restart_marker")
                    if execution_stage not in {
                        "RESTART_SUBMITTING",
                        "RESTART_ACCEPTED",
                    }:
                        restart_marker = None
                else:
                    restart_marker = None

                deployment = get_status_fn(namespace, deployment_name)
                mutation_observed = restart_mutation_observed(
                    preflight,
                    restart_marker,
                    deployment,
                )
                rollout_complete = deployment_rollout_complete(
                    preflight,
                    restart_marker,
                    deployment,
                )

                if submission_may_be_active and not mutation_observed:
                    outcome = "IN_PROGRESS"
                    reason_code = "SUBMISSION_OUTCOME_UNRESOLVED"
                elif not mutation_observed:
                    outcome = "UNKNOWN"
                    reason_code = "RESTART_OUTCOME_UNCERTAIN"
                    summary["uncertain"] += 1
                elif deployment_rollout_failed(deployment):
                    outcome = "FAILED"
                    reason_code = "ROLLOUT_DEADLINE_EXCEEDED"
                    summary["degraded"] += 1
                elif not rollout_complete:
                    outcome = "UNKNOWN"
                    reason_code = "ROLLOUT_NOT_COMPLETE"
                    summary["uncertain"] += 1
                elif deployment_ready(deployment):
                    outcome = "SUCCEEDED"
                    reason_code = "DEPLOYMENT_CURRENTLY_HEALTHY"
                    summary["healthy"] += 1
                elif deployment_pod_snapshot_incomplete(deployment):
                    outcome = "UNKNOWN"
                    reason_code = "POD_SNAPSHOT_INCOMPLETE"
                    summary["uncertain"] += 1
                else:
                    outcome = "FAILED"
                    reason_code = "ROLLOUT_COMPLETE_BUT_UNHEALTHY"
                    summary["degraded"] += 1

            except Exception:
                if submission_may_be_active:
                    outcome = "IN_PROGRESS"
                    reason_code = "SUBMISSION_STATUS_UNAVAILABLE"
                else:
                    outcome = "UNKNOWN"
                    reason_code = "INFRASTRUCTURE_STATUS_UNAVAILABLE"
                    summary["uncertain"] += 1

        summary["results"].append(
            {
                "attempt_id": attempt["attempt_id"],
                "outcome": outcome,
                "reason_code": reason_code,
                "evidence": {
                    "execution_protocol": details.get("execution_protocol"),
                    "execution_stage": (
                        details.get("execution", {}).get("stage")
                        if isinstance(details.get("execution"), dict)
                        else None
                    ),
                    "restart_marker": (
                        details.get("execution", {}).get("restart_marker")
                        if isinstance(details.get("execution"), dict)
                        else None
                    ),
                },
            }
        )

    return summary
