import secrets
from typing import Any

from cloudheal_engine.recovery.ports import RecoveryAttemptStore


def _new_restart_marker(preflight_marker: str | None) -> str:
    while True:
        marker = f"cloudheal-recovery-{secrets.token_urlsafe(32)}"
        if marker != preflight_marker:
            return marker


def coordinate_recovery(
    detection: dict[str, Any],
    action: str = "RESTART_DEPLOYMENT",
    trigger: str = "manual",
    *,
    recovery_store: RecoveryAttemptStore,
    evaluate_policy_fn=None,
    capacity_available: bool | None = None,
    capacity_required: bool = False,
    kubernetes_recovery_in_progress: bool = False,
    preflight_restart_marker: str | None = None,
) -> dict[str, Any]:
    """Validate and claim a recovery attempt without executing remediation."""

    if evaluate_policy_fn is None:
        from cloudheal_engine.policies.recovery_policy import evaluate_recovery_action

        evaluate_policy_fn = evaluate_recovery_action

    if not isinstance(detection, dict):
        return {
            "accepted": False,
            "stage": "VALIDATION",
            "reason_code": "INVALID_DETECTION",
        }

    incident = detection.get("incident")

    if not isinstance(incident, dict):
        return {
            "accepted": False,
            "stage": "VALIDATION",
            "reason_code": "INVALID_INCIDENT",
        }

    namespace = detection.get("namespace")
    deployment_name = detection.get("deployment")

    if (
        not isinstance(namespace, str)
        or not namespace.strip()
        or not isinstance(deployment_name, str)
        or not deployment_name.strip()
    ):
        return {
            "accepted": False,
            "stage": "VALIDATION",
            "reason_code": "INVALID_TARGET",
        }

    policy = evaluate_policy_fn(
        incident=incident,
        action=action,
        capacity_available=capacity_available,
        capacity_required=capacity_required,
        kubernetes_recovery_in_progress=kubernetes_recovery_in_progress,
    )

    if not policy["allowed"]:
        return {
            "accepted": False,
            "stage": "POLICY",
            "reason_code": policy["reason_code"],
            "reason": policy["reason"],
        }

    incident_id = incident.get("incident_id")

    if not isinstance(incident_id, int) or isinstance(incident_id, bool):
        return {
            "accepted": False,
            "stage": "VALIDATION",
            "reason_code": "INVALID_INCIDENT_ID",
        }

    restart_marker = _new_restart_marker(preflight_restart_marker)
    claim = recovery_store.claim_recovery_attempt(
        incident_id=incident_id,
        action=action,
        details={
            "execution_protocol": 3,
            "namespace": namespace,
            "deployment": deployment_name,
            "execution": {
                "stage": "INITIALIZING",
                "restart_marker": restart_marker,
            },
            "resource_key": (
                f"kubernetes:deployment:{namespace}:{deployment_name}"
            ),
            "trigger": trigger,
            "policy": {
                "allowed": policy["allowed"],
                "reason_code": policy["reason_code"],
                "reason": policy["reason"],
            },
        },
    )

    if not claim["claimed"]:
        return {
            "accepted": False,
            "stage": "CLAIM",
            "reason_code": claim["reason_code"],
            "attempt_id": claim.get("attempt_id"),
        }

    return {
        "accepted": True,
        "stage": "CLAIMED",
        "reason_code": "RECOVERY_ATTEMPT_CLAIMED",
        "attempt_id": claim["attempt_id"],
        "incident_id": incident_id,
        "action": action,
        "status": "IN_PROGRESS",
        "execution_started": False,
        "restart_marker": restart_marker,
    }
