import asyncio
import sqlite3
from unittest.mock import ANY, patch

from fastapi.testclient import TestClient
from kubernetes import config
from kubernetes.client.rest import ApiException
import pytest

from cloudheal_control_plane.api import app
from cloudheal_control_plane.database import (
    claim_recovery_attempt,
    finish_recovery_attempt,
    list_incident_history,
    observe_incident,
)
from auth_helpers import api_headers


BASE_PATH = (
    "/incidents/kubernetes/namespaces/"
    "cloudheal-test/deployments/nginx-test"
)


def test_healthy_deployment_returns_no_incident():
    expected = {
        "incident_detected": False,
        "classification": "HEALTHY",
        "namespace": "cloudheal-test",
        "deployment": "nginx-test",
        "observed_at": "2026-10-25T10:00:00+00:00",
        "evidence": {
            "desired_replicas": 1,
            "ready_replicas": 1,
            "available_replicas": 1,
            "unhealthy_pods": [],
            "reasons": [],
        },
    }

    with patch(
        "cloudheal_control_plane.api.detect_deployment_incident",
        return_value=expected,
    ) as mock_detector:
        with TestClient(app, headers=api_headers()) as client:
            response = client.get(BASE_PATH)

    assert response.status_code == 200
    assert response.json() == expected

    mock_detector.assert_called_once_with(
        namespace="cloudheal-test",
        deployment_name="nginx-test",
    )


def test_missing_deployment_returns_404():
    with patch(
        "cloudheal_control_plane.api.detect_deployment_incident",
        side_effect=ApiException(status=404, reason="Not Found"),
    ):
        with TestClient(app, headers=api_headers()) as client:
            response = client.get(BASE_PATH)

    assert response.status_code == 404
    assert response.json()["detail"] == "Kubernetes Deployment not found"


def test_kubernetes_api_failure_returns_502():
    with patch(
        "cloudheal_control_plane.api.detect_deployment_incident",
        side_effect=ApiException(status=500, reason="Internal Server Error"),
    ):
        with TestClient(app, headers=api_headers()) as client:
            response = client.get(BASE_PATH)

    assert response.status_code == 502
    assert response.json()["detail"] == "Kubernetes API request failed"


def test_missing_kubeconfig_returns_503():
    with patch(
        "cloudheal_control_plane.api.detect_deployment_incident",
        side_effect=config.ConfigException("Kubeconfig unavailable"),
    ):
        with TestClient(app, headers=api_headers()) as client:
            response = client.get(BASE_PATH)

    assert response.status_code == 503
    assert response.json()["detail"] == (
        "Kubernetes configuration is unavailable"
    )


def test_database_failure_returns_sanitized_503():
    with patch(
        "cloudheal_control_plane.api.list_incident_history",
        side_effect=sqlite3.OperationalError(
            "sensitive database location unavailable"
        ),
    ):
        with TestClient(app, headers=api_headers()) as client:
            response = client.get("/incidents/history")

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Control Plane database is unavailable"
    }


def test_recovery_endpoint_rejects_healthy_deployment():
    healthy_detection = {
        "incident_detected": False,
        "classification": "HEALTHY",
        "namespace": "cloudheal-test",
        "deployment": "nginx-test",
    }

    with patch(
        "cloudheal_control_plane.api.detect_deployment_incident",
        return_value=healthy_detection,
    ), patch(
        "cloudheal_control_plane.api.execute_recovery"
    ) as mock_executor:
        with TestClient(app, headers=api_headers()) as client:
            response = client.post(
                BASE_PATH + "/recover"
            )

    assert response.status_code == 409
    mock_executor.assert_not_called()


def test_recovery_preflight_unavailable_returns_503():
    degraded_detection = {
        "incident_detected": True,
        "classification": "DEPLOYMENT_DEGRADED",
        "namespace": "cloudheal-test",
        "deployment": "nginx-test",
    }
    preflight_unavailable = {
        "accepted": False,
        "stage": "PREFLIGHT",
        "reason_code": "KUBERNETES_STATUS_UNAVAILABLE",
        "error_type": "ApiException",
    }

    with patch(
        "cloudheal_control_plane.api.detect_deployment_incident",
        return_value=degraded_detection,
    ), patch(
        "cloudheal_control_plane.api.execute_recovery",
        return_value=preflight_unavailable,
    ):
        with TestClient(app, headers=api_headers()) as client:
            response = client.post(BASE_PATH + "/recover")

    assert response.status_code == 503
    assert response.json() == {
        "detail": (
            "Kubernetes status is unavailable; recovery was not started"
        )
    }


def test_recovery_endpoint_executes_for_degraded_deployment():
    degraded_detection = {
        "incident_detected": True,
        "classification": "DEPLOYMENT_DEGRADED",
        "namespace": "cloudheal-test",
        "deployment": "nginx-test",
        "incident": {
            "incident_id": 123,
            "status": "OPEN",
            "classification": "DEPLOYMENT_DEGRADED",
            "evidence": {"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
        },
    }
    recovery_result = {
        "accepted": True,
        "stage": "VERIFICATION",
        "status": "SUCCEEDED",
        "reason_code": "DEPLOYMENT_HEALTHY_AFTER_RESTART",
    }

    with patch(
        "cloudheal_control_plane.api.detect_deployment_incident",
        return_value=degraded_detection,
    ), patch(
        "cloudheal_control_plane.api.execute_recovery",
        return_value=recovery_result,
    ) as mock_executor:
        with TestClient(app, headers=api_headers()) as client:
            response = client.post(
                BASE_PATH + "/recover"
            )

    assert response.status_code == 200
    assert response.json() == recovery_result
    mock_executor.assert_called_once_with(
        degraded_detection,
        recovery_store=ANY,
    )


def test_reconciliation_loop_retries_after_transient_read_failure():
    from cloudheal_control_plane import api

    calls = 0

    async def stop_after_second_iteration(_delay):
        if calls == 2:
            raise asyncio.CancelledError

    def reconcile_once():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("temporary Kubernetes read failure")
        return {"examined": 1, "healthy": 1}

    with (
        patch(
            "cloudheal_control_plane.api.reconcile_recovery_attempts",
            side_effect=reconcile_once,
        ),
        patch(
            "cloudheal_control_plane.api.asyncio.sleep",
            new=stop_after_second_iteration,
        ),
    ):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(api._recovery_reconciliation_loop())

    assert calls == 2


def test_uncertain_attempt_resolution_requires_admin_and_audits_acknowledgment():
    incident = observe_incident(
        resource_key="kubernetes:deployment:default:manual-resolution-api",
        classification="DEPLOYMENT_DEGRADED",
        evidence={"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
        observed_at="2026-10-29T00:00:00+00:00",
    )
    attempt = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={
            "execution_protocol": 3,
            "execution": {
                "stage": "RESTART_ACCEPTED",
                "restart_marker": "cloudheal-recovery-confirmed-api-test",
                "restart_result": {
                    "accepted": True,
                    "restarted_at": "cloudheal-recovery-confirmed-api-test",
                },
            },
        },
    )
    finish_recovery_attempt(
        attempt_id=attempt["attempt_id"],
        status="UNKNOWN",
        reason_code="RESTART_OUTCOME_UNCERTAIN",
    )

    with TestClient(app, headers=api_headers("viewer")) as client:
        forbidden = client.post(
            f"/recovery-attempts/{attempt['attempt_id']}/resolve-uncertain",
            json={
                "reason": "Reviewed the current cluster state.",
                "acknowledge_possible_duplicate": True,
            },
        )
    assert forbidden.status_code == 403

    with TestClient(app, headers=api_headers()) as client:
        rejected = client.post(
            f"/recovery-attempts/{attempt['attempt_id']}/resolve-uncertain",
            json={
                "reason": "Reviewed the current cluster state.",
                "acknowledge_possible_duplicate": False,
            },
        )
        response = client.post(
            f"/recovery-attempts/{attempt['attempt_id']}/resolve-uncertain",
            json={
                "reason": "Reviewed the current cluster state.",
                "acknowledge_possible_duplicate": True,
            },
        )

    assert rejected.status_code == 422
    assert response.status_code == 200
    assert response.json()["status"] == "RESOLVED_UNCERTAIN"
    assert response.json()["operator_resolution"][
        "acknowledged_possible_duplicate"
    ] is True
    assert response.json()["operator_resolution"]["actor_role"] == "admin"


def test_recovery_api_returns_the_persisted_terminal_result():
    from cloudheal_control_plane import api
    from cloudheal_engine.recovery.executor import (
        execute_recovery as engine_execute_recovery,
    )

    incident = observe_incident(
        resource_key="kubernetes:deployment:default:finalizer-race-api",
        classification="DEPLOYMENT_DEGRADED",
        evidence={"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
        observed_at="2026-10-29T00:00:00+00:00",
    )
    attempt = claim_recovery_attempt(
        incident_id=incident["incident_id"],
        action="RESTART_DEPLOYMENT",
        details={"namespace": "default", "deployment": "finalizer-race-api"},
    )
    finish_recovery_attempt(
        attempt_id=attempt["attempt_id"],
        status="FAILED",
        reason_code="OTHER_FINALIZER_WON",
    )
    marker = "cloudheal-recovery-random-finalizer-marker"
    preflight = {
        "desired_replicas": 1,
        "replicas": 1,
        "ready_replicas": 1,
        "available_replicas": 1,
        "updated_replicas": 1,
        "generation": 4,
        "observed_generation": 4,
        "template_restart_timestamp": None,
        "conditions": [],
        "pods": [{"ready": True, "phase": "Running"}],
    }
    after_restart = {
        **preflight,
        "generation": 5,
        "observed_generation": 5,
        "template_restart_timestamp": marker,
        "conditions": [
            {
                "type": "Progressing",
                "status": "True",
                "reason": "NewReplicaSetAvailable",
            }
        ],
    }

    def run_with_racing_finalizer(detection, *, recovery_store):
        def finish_with_conflict(**kwargs):
            return finish_recovery_attempt(**kwargs)

        return engine_execute_recovery(
            detection,
            restart_fn=lambda namespace, deployment, *, restart_marker: {
                "accepted": True,
                "restarted_at": restart_marker,
            },
            get_status_fn=lambda namespace, deployment: next(
                statuses
            ),
            finish_fn=finish_with_conflict,
            record_progress_fn=lambda **kwargs: {"updated": True},
            is_rollout_in_progress_fn=lambda status: False,
            recovery_store=recovery_store,
            coordinate_recovery_fn=lambda *args, **kwargs: {
                "accepted": True,
                "attempt_id": attempt["attempt_id"],
                "execution_started": False,
                "restart_marker": marker,
            },
            verification_timeout_seconds=0,
        )

    statuses = iter([preflight, after_restart])
    degraded_detection = {
        "incident_detected": True,
        "namespace": "default",
        "deployment": "finalizer-race-api",
        "incident": {
            "incident_id": incident["incident_id"],
            "status": "OPEN",
            "classification": "DEPLOYMENT_DEGRADED",
            "evidence": {"reasons": ["READY_REPLICAS_BELOW_DESIRED"]},
        },
    }
    with (
        patch(
            "cloudheal_control_plane.api.detect_deployment_incident",
            return_value=degraded_detection,
        ),
        patch(
            "cloudheal_control_plane.api.execute_recovery",
            side_effect=run_with_racing_finalizer,
        ),
        TestClient(app, headers=api_headers()) as client,
    ):
        response = client.post(
            "/incidents/kubernetes/namespaces/default/"
            "deployments/finalizer-race-api/recover"
        )

    persisted = next(
        item
        for item in list_incident_history()
        if item["incident_id"] == incident["incident_id"]
    )["recovery_attempts"][0]
    assert response.status_code == 200
    assert response.json()["status"] == persisted["status"] == "FAILED"
    assert response.json()["reason_code"] == "OTHER_FINALIZER_WON"
