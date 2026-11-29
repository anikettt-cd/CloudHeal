from unittest.mock import patch

from cloudheal_control_plane.persistence.recovery_attempts import (
    SqliteRecoveryAttemptStore,
    recovery_attempt_store,
)


def test_sqlite_recovery_attempt_store_delegates_to_database():
    expected = {"claimed": True, "attempt_id": 42}
    kwargs = {
        "incident_id": 7,
        "action": "RESTART_DEPLOYMENT",
        "details": {"trigger": "manual"},
        "max_attempts": 2,
        "cooldown_seconds": 10.0,
        "backoff_multiplier": 2.0,
        "max_cooldown_seconds": 100.0,
    }

    with patch(
        "cloudheal_control_plane.persistence.recovery_attempts.claim_recovery_attempt",
        return_value=expected,
    ) as mocked:
        store = SqliteRecoveryAttemptStore()
        result = store.claim_recovery_attempt(**kwargs)

    assert result == expected
    mocked.assert_called_once_with(**kwargs)


def test_module_level_store_is_sqlite_adapter():
    assert isinstance(recovery_attempt_store, SqliteRecoveryAttemptStore)
