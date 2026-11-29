"""Control Plane persistence adapters."""

from .recovery_attempts import recovery_attempt_store

__all__ = ["recovery_attempt_store"]
