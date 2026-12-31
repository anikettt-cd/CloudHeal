import asyncio
import logging
import os

from cloudheal_control_plane.infrastructure.incident_detector import (
    detect_deployment_incident,
)
from cloudheal_control_plane.infrastructure.async_utils import (
    run_blocking_to_completion,
)

from cloudheal_control_plane.persistence import recovery_attempt_store
from cloudheal_control_plane.self_healing.recovery_executor import (
    execute_recovery,
)

__all__ = ["detect_deployment_incident"]


logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 15
DEFAULT_MONITOR_CONCURRENCY = 4


def get_monitor_targets() -> list[tuple[str, str]]:
    """Return explicitly configured Kubernetes namespace/deployment pairs."""

    raw_targets = os.getenv("CLOUDHEAL_MONITOR_TARGETS", "").strip()

    if not raw_targets:
        return []

    targets = []

    for item in raw_targets.split(","):
        parts = item.strip().split("/")

        if len(parts) != 2 or not all(parts):
            logger.warning(
                "Ignoring invalid monitoring target; expected "
                "namespace/deployment.",
            )
            continue

        targets.append((parts[0], parts[1]))

    return list(dict.fromkeys(targets))


def get_monitor_interval() -> int:
    """Return the monitoring interval, with a safe minimum of one second."""

    raw_interval = os.getenv(
        "CLOUDHEAL_MONITOR_INTERVAL_SECONDS",
        str(DEFAULT_INTERVAL_SECONDS),
    )

    try:
        return max(1, int(raw_interval))
    except ValueError:
        logger.warning(
            "Invalid monitoring interval %r; using %s seconds.",
            raw_interval,
            DEFAULT_INTERVAL_SECONDS,
        )
        return DEFAULT_INTERVAL_SECONDS


def get_monitor_concurrency() -> int:
    raw_concurrency = os.getenv(
        "CLOUDHEAL_MONITOR_CONCURRENCY",
        str(DEFAULT_MONITOR_CONCURRENCY),
    )
    try:
        return min(32, max(1, int(raw_concurrency)))
    except ValueError:
        logger.warning(
            "Invalid monitor concurrency; using the default of %s",
            DEFAULT_MONITOR_CONCURRENCY,
        )
        return DEFAULT_MONITOR_CONCURRENCY


def is_auto_recovery_enabled() -> bool:
    """Return whether automatic recovery is explicitly enabled."""

    return os.getenv(
        "CLOUDHEAL_AUTO_RECOVERY_ENABLED",
        "false",
    ).strip().lower() in {"1", "true", "yes", "on"}


async def _process_monitor_target(
    namespace: str,
    deployment_name: str,
    semaphore: asyncio.Semaphore,
) -> None:
    async with semaphore:
        try:
            result = await run_blocking_to_completion(
                detect_deployment_incident,
                namespace,
                deployment_name,
            )
            logger.warning(
                "Incident monitor detector returned: %s/%s classification=%s",
                namespace,
                deployment_name,
                result["classification"],
            )

            if not result["incident_detected"]:
                logger.info(
                    "Incident monitor check completed: namespace=%s "
                    "deployment=%s classification=%s observed_at=%s",
                    namespace,
                    deployment_name,
                    result["classification"],
                    result["observed_at"],
                )
                return

            if is_auto_recovery_enabled():
                incident = result.get("incident")
                incident_id = (
                    incident.get("incident_id")
                    if isinstance(incident, dict)
                    else None
                )
                if (
                    not isinstance(incident_id, int)
                    or isinstance(incident_id, bool)
                ):
                    logger.error(
                        "Automatic recovery skipped: invalid incident ID"
                    )
                else:
                    recovery_result = await run_blocking_to_completion(
                        execute_recovery,
                        result,
                        trigger="automatic",
                        recovery_store=recovery_attempt_store,
                    )
                    logger.info(
                        "Automatic recovery result: "
                        "incident_id=%s result=%s",
                        incident_id,
                        recovery_result,
                    )

            logger.warning(
                "Incident detected: namespace=%s deployment=%s "
                "classification=%s observed_at=%s",
                namespace,
                deployment_name,
                result["classification"],
                result["observed_at"],
            )
        except Exception as exc:
            logger.error(
                "Incident monitoring failed (error_type=%s)",
                type(exc).__name__,
            )


async def incident_monitor_loop() -> None:
    """Periodically inspect configured Deployments and record incidents."""

    configured_targets = get_monitor_targets()

    if configured_targets:
        logger.info(
            "Incident monitor started: target_count=%s interval_seconds=%s",
            len(configured_targets),
            get_monitor_interval(),
        )
    else:
        logger.info(
            "Incident monitor started with no configured targets; "
            "Kubernetes monitoring is not configured. "
            "Set CLOUDHEAL_MONITOR_TARGETS to namespace/deployment pairs "
            "to enable monitoring. interval_seconds=%s",
            get_monitor_interval(),
        )
    while True:
        try:
            targets = get_monitor_targets()

            if targets:
                logger.debug(
                    "Incident monitor cycle: target_count=%s",
                    len(targets),
                )
            else:
                logger.debug(
                    "Incident monitor cycle: no targets configured"
                )

            concurrency = get_monitor_concurrency()
            semaphore = asyncio.Semaphore(concurrency)
            for batch_start in range(0, len(targets), concurrency):
                await asyncio.gather(
                    *(
                        _process_monitor_target(
                            namespace,
                            deployment_name,
                            semaphore,
                        )
                        for namespace, deployment_name in targets[
                            batch_start:batch_start + concurrency
                        ]
                    )
                )

        except Exception as exc:
            logger.error(
                "Incident monitoring cycle failed (error_type=%s)",
                type(exc).__name__,
            )

        await asyncio.sleep(get_monitor_interval())
