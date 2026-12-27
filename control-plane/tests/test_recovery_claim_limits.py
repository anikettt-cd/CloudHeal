from cloudheal_control_plane.database import claim_recovery_attempt, observe_incident, finish_recovery_attempt
from datetime import UTC, datetime, timedelta
import pytest


def make_incident():
    return observe_incident(
        resource_key="kubernetes:deployment:default:api",
        classification="DEPLOYMENT_DEGRADED",
        evidence={"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
        observed_at=datetime.now(UTC).isoformat(),
    )


def test_recovery_attempt_limit_is_enforced():
    incident = make_incident()
    first = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={"trigger": "manual"},
        max_attempts=1,
    )
    assert first["claimed"] is True
    finish_recovery_attempt(
        attempt_id=first["attempt_id"],
        status="FAILED",
        reason_code="RECOVERY_FAILED",
    )
    second = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={"trigger": "manual"},
        max_attempts=1,
    )
    assert second["claimed"] is False
    assert second["reason_code"] == "RECOVERY_ATTEMPT_LIMIT_REACHED"


def test_recovery_cooldown_is_enforced():
    incident = make_incident()
    first = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={"trigger": "manual"},
        cooldown_seconds=3600,
        max_attempts=10,
    )
    assert first["claimed"] is True
    finish_recovery_attempt(
        attempt_id=first["attempt_id"],
        status="FAILED",
        reason_code="RECOVERY_FAILED",
    )
    second = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={"trigger": "manual"},
        cooldown_seconds=3600,
        max_attempts=10,
    )
    assert second["claimed"] is False
    assert second["reason_code"] == "RECOVERY_COOLDOWN_ACTIVE"

import threading

def test_concurrent_recovery_claims_are_serialized():
    incident = make_incident()
    results = []

    def worker():
        results.append(claim_recovery_attempt(
            incident_id=incident["incident_id"],
            action="RESTART_DEPLOYMENT",
            details={"trigger": "manual"},
        ))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    claimed = [r for r in results if r["claimed"]]
    rejected = [r for r in results if not r["claimed"]]

    assert len(claimed) == 1
    assert len(rejected) == 1
    assert rejected[0]["reason_code"] == "RECOVERY_ALREADY_ACTIVE"


def _create_finished_attempt():
    incident = make_incident()
    attempt = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={"trigger": "manual"},
    )
    assert attempt["claimed"] is True

    finish_recovery_attempt(
        attempt_id=attempt["attempt_id"],
        status="FAILED",
        reason_code="RECOVERY_FAILED",
    )
    return incident, attempt


def test_recovery_cooldown_handles_naive_timestamps():
    from cloudheal_control_plane import database

    incident, attempt = _create_finished_attempt()

    with database.get_connection() as connection:
        connection.execute(
            """
            UPDATE recovery_attempts
            SET started_at = '2020-01-01T00:00:00',
                updated_at = '2020-01-01T00:00:00',
                finished_at = '2020-01-01T00:00:00'
            WHERE attempt_id = ?
            """,
            (attempt["attempt_id"],),
        )

    result = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        cooldown_seconds=3600,
        max_attempts=10,
    )

    assert result["claimed"] is True


def test_recovery_cooldown_handles_mixed_timezone_timestamps():
    from cloudheal_control_plane import database

    incident, attempt = _create_finished_attempt()

    with database.get_connection() as connection:
        connection.execute(
            """
            UPDATE recovery_attempts
            SET started_at = '2020-01-01T00:00:00',
                updated_at = '2020-01-01T00:00:00+00:00',
                finished_at = '2020-01-01T00:00:00+00:00'
            WHERE attempt_id = ?
            """,
            (attempt["attempt_id"],),
        )

    result = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        cooldown_seconds=3600,
        max_attempts=10,
    )

    assert result["claimed"] is True


def test_recovery_cooldown_handles_mixed_timezone_offsets():
    incident, attempt = _create_finished_attempt()

    from cloudheal_control_plane import database

    with database.get_connection() as connection:
        connection.execute(
            """
            UPDATE recovery_attempts
            SET started_at = '2020-01-01T05:30:00+05:30',
                updated_at = '2020-01-01T00:00:00+00:00',
                finished_at = '2020-01-01T00:30:00+00:30'
            WHERE attempt_id = ?
            """,
            (attempt["attempt_id"],),
        )

    result = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        cooldown_seconds=3600,
        max_attempts=10,
    )

    assert result["claimed"] is True


def test_invalid_timestamp_is_conservatively_blocked():
    incident, attempt = _create_finished_attempt()

    from cloudheal_control_plane import database

    with database.get_connection() as connection:
        connection.execute(
            """
            UPDATE recovery_attempts
            SET started_at = 'not-a-timestamp',
                updated_at = 'also-invalid',
                finished_at = 'invalid'
            WHERE attempt_id = ?
            """,
            (attempt["attempt_id"],),
        )

    result = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        cooldown_seconds=3600,
        max_attempts=10,
    )

    assert result["claimed"] is False
    assert result["reason_code"] == "RECOVERY_ATTEMPT_TIMESTAMP_INVALID"
    assert "retry_after_seconds" not in result


def test_mixed_valid_and_invalid_timestamp_is_conservatively_blocked():
    incident, attempt = _create_finished_attempt()

    from cloudheal_control_plane import database

    with database.get_connection() as connection:
        connection.execute(
            """
            UPDATE recovery_attempts
            SET started_at = '2020-01-01T00:00:00',
                updated_at = 'not-a-timestamp',
                finished_at = '2020-01-01T00:00:00+00:00'
            WHERE attempt_id = ?
            """,
            (attempt["attempt_id"],),
        )

    result = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        cooldown_seconds=3600,
        max_attempts=10,
    )

    assert result["claimed"] is False
    assert result["reason_code"] == "RECOVERY_ATTEMPT_TIMESTAMP_INVALID"
    assert "retry_after_seconds" not in result


def test_missing_started_at_is_conservatively_blocked():
    incident, attempt = _create_finished_attempt()

    from cloudheal_control_plane import database

    with database.get_connection() as connection:
        connection.execute(
            """
            UPDATE recovery_attempts
            SET started_at = ''
            WHERE attempt_id = ?
            """,
            (attempt["attempt_id"],),
        )

    result = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        cooldown_seconds=3600,
        max_attempts=10,
    )

    assert result["claimed"] is False
    assert result["reason_code"] == "RECOVERY_ATTEMPT_TIMESTAMP_INVALID"
    assert "retry_after_seconds" not in result


def test_missing_updated_at_is_conservatively_blocked():
    incident, attempt = _create_finished_attempt()

    from cloudheal_control_plane import database

    with database.get_connection() as connection:
        connection.execute(
            """
            UPDATE recovery_attempts
            SET updated_at = ''
            WHERE attempt_id = ?
            """,
            (attempt["attempt_id"],),
        )

    result = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        cooldown_seconds=3600,
        max_attempts=10,
    )

    assert result["claimed"] is False
    assert result["reason_code"] == "RECOVERY_ATTEMPT_TIMESTAMP_INVALID"
    assert "retry_after_seconds" not in result


def test_null_finished_at_is_allowed_for_active_attempt():
    from cloudheal_control_plane import database

    incident = make_incident()

    attempt = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={"trigger": "manual"},
        cooldown_seconds=3600,
        max_attempts=10,
    )

    assert attempt["claimed"] is True

    with database.get_connection() as connection:
        row = connection.execute(
            """
            SELECT finished_at
            FROM recovery_attempts
            WHERE attempt_id = ?
            """,
            (attempt["attempt_id"],),
        ).fetchone()

    assert row["finished_at"] is None


def test_exponential_backoff_increases_for_second_attempt():
    incident = make_incident()
    from cloudheal_control_plane import database

    fixed_now = datetime(2026, 1, 1, tzinfo=UTC)
    fixed_timestamp = fixed_now.isoformat()

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return fixed_now.replace(tzinfo=None)
            return fixed_now

    original_datetime = database.datetime
    database.datetime = FixedDateTime
    try:
        with database.get_connection() as connection:
            connection.execute(
                "DELETE FROM recovery_attempts WHERE incident_id = ?",
                (incident["incident_id"],),
            )
            connection.execute(
                """
                INSERT INTO recovery_attempts (
                    incident_id, action, status, details,
                    started_at, updated_at, finished_at
                )
                VALUES (?, 'RESTART_DEPLOYMENT', 'FAILED', '{}', ?, ?, ?)
                """,
                (
                    incident["incident_id"],
                    fixed_timestamp,
                    fixed_timestamp,
                    fixed_timestamp,
                ),
            )
            one_attempt = database._recovery_claim_limits(
                connection,
                incident["incident_id"],
                max_attempts=10,
                cooldown_seconds=100,
                backoff_multiplier=2,
                max_cooldown_seconds=1000,
            )

            connection.execute(
                """
                INSERT INTO recovery_attempts (
                    incident_id, action, status, details,
                    started_at, updated_at, finished_at
                )
                VALUES (?, 'RESTART_DEPLOYMENT', 'FAILED', '{}', ?, ?, ?)
                """,
                (
                    incident["incident_id"],
                    fixed_timestamp,
                    fixed_timestamp,
                    fixed_timestamp,
                ),
            )
            two_attempts = database._recovery_claim_limits(
                connection,
                incident["incident_id"],
                max_attempts=10,
                cooldown_seconds=100,
                backoff_multiplier=2,
                max_cooldown_seconds=1000,
            )
    finally:
        database.datetime = original_datetime

    assert one_attempt["reason_code"] == "RECOVERY_COOLDOWN_ACTIVE"
    assert two_attempts["reason_code"] == "RECOVERY_COOLDOWN_ACTIVE"
    assert one_attempt["retry_after_seconds"] == 100
    assert two_attempts["retry_after_seconds"] == 200


def test_exponential_backoff_is_capped_and_overflow_safe():
    incident = make_incident()
    from cloudheal_control_plane import database

    fixed_now = datetime(2026, 1, 1, tzinfo=UTC)
    fixed_timestamp = fixed_now.isoformat()

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return fixed_now.replace(tzinfo=None)
            return fixed_now

    original_datetime = database.datetime
    database.datetime = FixedDateTime
    try:
        with database.get_connection() as connection:
            connection.execute(
                "DELETE FROM recovery_attempts WHERE incident_id = ?",
                (incident["incident_id"],),
            )
            for _ in range(1100):
                connection.execute(
                    """
                    INSERT INTO recovery_attempts (
                        incident_id, action, status, details,
                        started_at, updated_at, finished_at
                    )
                    VALUES (?, 'RESTART_DEPLOYMENT', 'FAILED', '{}', ?, ?, ?)
                    """,
                    (
                        incident["incident_id"],
                        fixed_timestamp,
                        fixed_timestamp,
                        fixed_timestamp,
                    ),
                )

            result = database._recovery_claim_limits(
                connection,
                incident["incident_id"],
                max_attempts=2000,
                cooldown_seconds=100,
                backoff_multiplier=2,
                max_cooldown_seconds=500,
            )
    finally:
        database.datetime = original_datetime

    assert result["reason_code"] == "RECOVERY_COOLDOWN_ACTIVE"
    assert 0 <= result["retry_after_seconds"] <= 500
    assert result["retry_after_seconds"] == 500


def test_max_attempts_zero_means_unlimited():
    incident = make_incident()

    for _ in range(3):
        attempt = claim_recovery_attempt(
            incident_id=incident["incident_id"],
            action="RESTART_DEPLOYMENT",
            details={"trigger": "manual"},
            max_attempts=0,
        )
        assert attempt["claimed"] is True
        finish_recovery_attempt(
            attempt["attempt_id"],
            "SUCCEEDED",
            "DEPLOYMENT_HEALTHY_AFTER_RESTART",
        )


@pytest.mark.parametrize("max_attempts", [-1, True, False, 1.5, "3"])
def test_invalid_max_attempts_use_safe_default(max_attempts):
    incident = make_incident()

    first = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={"trigger": "manual"},
        max_attempts=max_attempts,
    )

    assert first["claimed"] is True
    finish_recovery_attempt(first["attempt_id"], "FAILED", "RECOVERY_FAILED")

    for claim_number in range(2, 4):
        attempt = claim_recovery_attempt(
            incident_id=incident["incident_id"],
            action="RESTART_DEPLOYMENT",
            details={"trigger": "manual"},
            max_attempts=max_attempts,
        )
        assert attempt["claimed"] is True
        finish_recovery_attempt(
            attempt["attempt_id"],
            "FAILED",
            "RECOVERY_FAILED",
        )

    fourth = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={"trigger": "manual"},
        max_attempts=max_attempts,
    )

    assert fourth["claimed"] is False
    assert fourth["reason_code"] == "RECOVERY_ATTEMPT_LIMIT_REACHED"


@pytest.mark.parametrize("cooldown", [-1, float("inf"), float("-inf"), "invalid", True])
def test_invalid_cooldown_values_use_documented_disabled_default(cooldown):
    incident = make_incident()

    first = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={"trigger": "manual"},
        max_attempts=10,
        cooldown_seconds=cooldown,
    )

    assert first["claimed"] is True
    finish_recovery_attempt(first["attempt_id"], "FAILED", "RECOVERY_FAILED")

    second = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={"trigger": "manual"},
        max_attempts=10,
        cooldown_seconds=cooldown,
    )

    assert second["claimed"] is True


@pytest.mark.parametrize(
    "backoff",
    [-1, 0, float("inf"), float("-inf"), "invalid", True],
)
def test_invalid_backoff_values_use_safe_default(backoff):
    from cloudheal_control_plane import database

    incident = make_incident()
    with database.get_connection() as connection:
        fixed_now = datetime(2026, 1, 1, tzinfo=UTC)
        timestamp = fixed_now.isoformat()
        connection.execute(
            """
            INSERT INTO recovery_attempts (
                incident_id, action, status, details,
                started_at, updated_at, finished_at
            )
            VALUES (?, 'RESTART_DEPLOYMENT', 'FAILED', '{}', ?, ?, ?)
            """,
            (
                incident["incident_id"],
                timestamp,
                timestamp,
                timestamp,
            ),
        )

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                if tz is None:
                    return fixed_now.replace(tzinfo=None)
                return fixed_now

        original_datetime = database.datetime
        database.datetime = FixedDateTime
        try:
            result = database._recovery_claim_limits(
                connection,
                incident["incident_id"],
                max_attempts=10,
                cooldown_seconds=10,
                backoff_multiplier=backoff,
                max_cooldown_seconds=100,
            )
        finally:
            database.datetime = original_datetime

    assert result["reason_code"] == "RECOVERY_COOLDOWN_ACTIVE"
    assert result["retry_after_seconds"] == 10
