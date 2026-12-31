import asyncio
import threading
import time
from unittest.mock import ANY, AsyncMock, patch

from cloudheal_control_plane.infrastructure.incident_monitor import (
    get_monitor_interval,
    get_monitor_concurrency,
    get_monitor_targets,
    _process_monitor_target,
    incident_monitor_loop,
)


def test_monitor_targets_are_read_from_environment(monkeypatch):
    monkeypatch.setenv(
        "CLOUDHEAL_MONITOR_TARGETS",
        "cloudheal-test/nginx-test,default/my-api",
    )

    assert get_monitor_targets() == [
        ("cloudheal-test", "nginx-test"),
        ("default", "my-api"),
    ]


def test_duplicate_monitor_targets_are_removed(monkeypatch):
    monkeypatch.setenv(
        "CLOUDHEAL_MONITOR_TARGETS",
        "default/api,default/api",
    )
    assert get_monitor_targets() == [("default", "api")]


def test_monitor_targets_default_to_empty(monkeypatch):
    monkeypatch.delenv("CLOUDHEAL_MONITOR_TARGETS", raising=False)

    assert get_monitor_targets() == []


def test_invalid_monitor_targets_are_ignored(monkeypatch):
    monkeypatch.setenv(
        "CLOUDHEAL_MONITOR_TARGETS",
        "cloudheal-test/nginx-test,invalid-target,default/my-api",
    )

    assert get_monitor_targets() == [
        ("cloudheal-test", "nginx-test"),
        ("default", "my-api"),
    ]


def test_monitor_interval_defaults_to_15_seconds(monkeypatch):
    monkeypatch.delenv(
        "CLOUDHEAL_MONITOR_INTERVAL_SECONDS",
        raising=False,
    )

    assert get_monitor_interval() == 15


def test_monitor_interval_has_minimum_of_one_second(monkeypatch):
    monkeypatch.setenv("CLOUDHEAL_MONITOR_INTERVAL_SECONDS", "0")

    assert get_monitor_interval() == 1


def test_invalid_monitor_interval_uses_default(monkeypatch):
    monkeypatch.setenv("CLOUDHEAL_MONITOR_INTERVAL_SECONDS", "invalid")

    assert get_monitor_interval() == 15


def test_monitor_concurrency_is_bounded(monkeypatch):
    monkeypatch.setenv("CLOUDHEAL_MONITOR_CONCURRENCY", "100")
    assert get_monitor_concurrency() == 32


def test_monitor_targets_process_with_bounded_concurrency():
    lock = threading.Lock()
    active = 0
    maximum_active = 0

    def fake_detector(namespace, deployment_name):
        nonlocal active, maximum_active
        with lock:
            active += 1
            maximum_active = max(maximum_active, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return {
            "incident_detected": False,
            "classification": "HEALTHY",
            "observed_at": "2026-02-01T00:00:00+00:00",
        }

    async def run_targets():
        semaphore = asyncio.Semaphore(2)
        with patch(
            "cloudheal_control_plane.infrastructure.incident_monitor."
            "detect_deployment_incident",
            side_effect=fake_detector,
        ):
            await asyncio.gather(
                *(
                    _process_monitor_target("default", f"api-{index}", semaphore)
                    for index in range(6)
                )
            )

    asyncio.run(run_targets())

    assert maximum_active == 2


def test_monitor_continues_after_one_target_fails(monkeypatch):
    monkeypatch.setenv(
        "CLOUDHEAL_MONITOR_TARGETS",
        "default/broken-app,default/healthy-app",
    )
    monkeypatch.setenv("CLOUDHEAL_MONITOR_INTERVAL_SECONDS", "15")

    def fake_detector(namespace, deployment_name):
        if deployment_name == "broken-app":
            raise RuntimeError("Simulated Kubernetes API failure")

        return {"incident_detected": False}

    async def stop_after_one_cycle(_seconds):
        raise asyncio.CancelledError

    with (
        patch(
            "cloudheal_control_plane.infrastructure.incident_monitor."
            "detect_deployment_incident",
            side_effect=fake_detector,
        ) as mock_detector,
        patch(
            "cloudheal_control_plane.infrastructure.incident_monitor."
            "asyncio.sleep",
            new=AsyncMock(side_effect=stop_after_one_cycle),
        ),
    ):
        try:
            asyncio.run(incident_monitor_loop())
        except asyncio.CancelledError:
            pass

    assert mock_detector.call_count == 2
    mock_detector.assert_any_call("default", "broken-app")
    mock_detector.assert_any_call("default", "healthy-app")


def test_shutdown_waits_for_in_flight_automatic_recovery(monkeypatch):
    recovery_started = threading.Event()
    allow_recovery_to_finish = threading.Event()
    recovery_finished = threading.Event()
    monkeypatch.setenv("CLOUDHEAL_AUTO_RECOVERY_ENABLED", "true")

    detection = {
        "incident_detected": True,
        "classification": "DEPLOYMENT_DEGRADED",
        "namespace": "default",
        "deployment": "api",
        "observed_at": "2026-12-31T00:00:00+00:00",
        "incident": {"incident_id": 88},
    }

    def finish_recovery(*args, **kwargs):
        recovery_started.set()
        allow_recovery_to_finish.wait(timeout=2)
        recovery_finished.set()

    async def exercise_cancellation():
        target = asyncio.create_task(
            _process_monitor_target(
                "default",
                "api",
                asyncio.Semaphore(1),
            )
        )
        assert await asyncio.to_thread(recovery_started.wait, 1)
        target.cancel()
        await asyncio.sleep(0)
        assert not target.done()
        allow_recovery_to_finish.set()
        try:
            await target
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("Cancellation was not propagated")
        assert recovery_finished.is_set()

    with (
        patch(
            "cloudheal_control_plane.infrastructure.incident_monitor."
            "detect_deployment_incident",
            return_value=detection,
        ),
        patch(
            "cloudheal_control_plane.infrastructure.incident_monitor."
            "execute_recovery",
            side_effect=finish_recovery,
        ),
    ):
        asyncio.run(exercise_cancellation())


def test_auto_recovery_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv(
        "CLOUDHEAL_AUTO_RECOVERY_ENABLED",
        raising=False,
    )

    from cloudheal_control_plane.infrastructure.incident_monitor import (
        is_auto_recovery_enabled,
    )

    assert is_auto_recovery_enabled() is False


def test_monitor_invokes_recovery_when_enabled(monkeypatch):
    monkeypatch.setenv(
        "CLOUDHEAL_MONITOR_TARGETS",
        "cloudheal-test/cloudheal-recovery-demo",
    )
    monkeypatch.setenv("CLOUDHEAL_AUTO_RECOVERY_ENABLED", "true")

    result = {
        "incident_detected": True,
        "classification": "DEPLOYMENT_DEGRADED",
        "namespace": "cloudheal-test",
        "deployment": "cloudheal-recovery-demo",
        "observed_at": "2026-10-26T10:00:00+00:00",
        "incident": {"incident_id": 123},
        "evidence": {"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
    }

    async def stop_after_one_cycle(_seconds):
        raise asyncio.CancelledError

    with (
        patch(
            "cloudheal_control_plane.infrastructure.incident_monitor."
            "detect_deployment_incident",
            return_value=result,
        ),
        patch(
            "cloudheal_control_plane.infrastructure.incident_monitor."
            "execute_recovery",
        ) as mock_executor,
        patch(
            "cloudheal_control_plane.infrastructure.incident_monitor."
            "asyncio.sleep",
            new=AsyncMock(side_effect=stop_after_one_cycle),
        ),
    ):
        try:
            asyncio.run(incident_monitor_loop())
        except asyncio.CancelledError:
            pass

    mock_executor.assert_called_once_with(
        result,
        trigger="automatic",
        recovery_store=ANY,
    )


def test_monitor_does_not_recover_when_disabled(monkeypatch):
    monkeypatch.setenv(
        "CLOUDHEAL_MONITOR_TARGETS",
        "cloudheal-test/cloudheal-recovery-demo",
    )
    monkeypatch.setenv("CLOUDHEAL_AUTO_RECOVERY_ENABLED", "false")

    result = {
        "incident_detected": True,
        "classification": "DEPLOYMENT_DEGRADED",
        "namespace": "cloudheal-test",
        "deployment": "cloudheal-recovery-demo",
        "observed_at": "2026-10-26T10:00:00+00:00",
        "incident": {"incident_id": 124},
        "evidence": {"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
    }

    async def stop_after_one_cycle(_seconds):
        raise asyncio.CancelledError

    with (
        patch(
            "cloudheal_control_plane.infrastructure.incident_monitor."
            "detect_deployment_incident",
            return_value=result,
        ),
        patch(
            "cloudheal_control_plane.infrastructure.incident_monitor."
            "execute_recovery",
        ) as mock_executor,
        patch(
            "cloudheal_control_plane.infrastructure.incident_monitor."
            "asyncio.sleep",
            new=AsyncMock(side_effect=stop_after_one_cycle),
        ),
    ):
        try:
            asyncio.run(incident_monitor_loop())
        except asyncio.CancelledError:
            pass

    mock_executor.assert_not_called()
