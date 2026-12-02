"""Control Plane adapter for recovery-attempt reconciliation."""

from typing import Any, Callable

from cloudheal_control_plane.database import get_unresolved_recovery_attempts
from cloudheal_control_plane.providers.kubernetes.adapter import (
    get_deployment_status,
)
from cloudheal_engine.recovery.reconciler import (
    reconcile_recovery_attempts as _reconcile_recovery_attempts,
)


def reconcile_recovery_attempts(
    get_attempts_fn: Callable = get_unresolved_recovery_attempts,
    get_status_fn: Callable = get_deployment_status,
) -> dict[str, Any]:
    """Fetch unresolved attempts and delegate reconciliation to Engine."""

    attempts = get_attempts_fn()

    return _reconcile_recovery_attempts(
        attempts=attempts,
        get_status_fn=get_status_fn,
    )
