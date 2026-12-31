"""Control Plane adapter for recovery execution."""

import time
from typing import Any, Callable

from cloudheal_control_plane.database import (
    finish_recovery_attempt,
    update_recovery_attempt_progress,
)
from cloudheal_control_plane.providers.kubernetes.adapter import (
    restart_deployment,
    get_deployment_status,
    is_kubernetes_rollout_in_progress,
)
from cloudheal_engine.recovery.coordinator import coordinate_recovery
from cloudheal_engine.recovery.executor import (
    execute_recovery as _execute_recovery,
)
from cloudheal_engine.recovery.ports import RecoveryAttemptStore


def execute_recovery(
    detection: dict[str, Any],
    trigger: str = "manual",
    restart_fn: Callable = restart_deployment,
    get_status_fn: Callable = get_deployment_status,
    finish_fn: Callable = finish_recovery_attempt,
    verification_timeout_seconds: float = 30.0,
    poll_interval_seconds: float = 2.0,
    sleep_fn: Callable = time.sleep,
    monotonic_fn: Callable = time.monotonic,
    capacity_available: bool | None = None,
    capacity_required: bool = False,
    is_rollout_in_progress_fn: Callable = is_kubernetes_rollout_in_progress,
    *,
    recovery_store: RecoveryAttemptStore,
    record_progress_fn: Callable = update_recovery_attempt_progress,
) -> dict[str, Any]:
    """Delegate recovery orchestration to the CloudHeal Engine."""

    return _execute_recovery(
        detection=detection,
        trigger=trigger,
        restart_fn=restart_fn,
        get_status_fn=get_status_fn,
        finish_fn=finish_fn,
        record_progress_fn=record_progress_fn,
        is_rollout_in_progress_fn=is_rollout_in_progress_fn,
        recovery_store=recovery_store,
        coordinate_recovery_fn=coordinate_recovery,
        verification_timeout_seconds=verification_timeout_seconds,
        poll_interval_seconds=poll_interval_seconds,
        sleep_fn=sleep_fn,
        monotonic_fn=monotonic_fn,
        capacity_available=capacity_available,
        capacity_required=capacity_required,
    )
