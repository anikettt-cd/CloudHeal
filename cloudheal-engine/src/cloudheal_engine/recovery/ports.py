"""Persistence ports used by the CloudHeal Engine recovery coordinator."""

from typing import Any, Protocol


class RecoveryAttemptStore(Protocol):
    """Port for atomically claiming a recovery attempt.

    Implementations own transaction boundaries and storage details.
    The Engine must not import storage or infrastructure SDKs.
    """

    def claim_recovery_attempt(
        self,
        *,
        incident_id: int,
        action: str,
        details: dict[str, Any] | None = None,
        max_attempts: int | None = None,
        cooldown_seconds: float | None = None,
        backoff_multiplier: float | None = None,
        max_cooldown_seconds: float | None = None,
    ) -> dict[str, Any]:
        ...
