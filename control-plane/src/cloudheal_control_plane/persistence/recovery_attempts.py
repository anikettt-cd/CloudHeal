"""Control Plane adapter implementing Engine recovery persistence ports."""

from cloudheal_control_plane.database import claim_recovery_attempt
from cloudheal_engine.recovery.ports import RecoveryAttemptStore


class SqliteRecoveryAttemptStore:
    """SQLite-backed implementation of RecoveryAttemptStore.

    Delegates to the existing database function so transaction boundaries,
    schema, indexes, environment defaults, and lock behavior are unchanged.
    """

    def claim_recovery_attempt(
        self,
        *,
        incident_id: int,
        action: str,
        details: dict | None = None,
        max_attempts: int | None = None,
        cooldown_seconds: float | None = None,
        backoff_multiplier: float | None = None,
        max_cooldown_seconds: float | None = None,
    ) -> dict:
        return claim_recovery_attempt(
            incident_id=incident_id,
            action=action,
            details=details,
            max_attempts=max_attempts,
            cooldown_seconds=cooldown_seconds,
            backoff_multiplier=backoff_multiplier,
            max_cooldown_seconds=max_cooldown_seconds,
        )


recovery_attempt_store = SqliteRecoveryAttemptStore()
