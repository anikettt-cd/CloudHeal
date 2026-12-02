from cloudheal_engine.detection.deployment_detector import (
    detect_deployment_incident,
)


def make_deployment(
    *,
    desired=2,
    ready=2,
    available=2,
    pods=None,
):
    return {
        "desired_replicas": desired,
        "ready_replicas": ready,
        "available_replicas": available,
        "pods": pods
        if pods is not None
        else [
            {
                "name": "api-pod-1",
                "phase": "Running",
                "ready": True,
                "containers": [{"restart_count": 0}],
            },
            {
                "name": "api-pod-2",
                "phase": "Running",
                "ready": True,
                "containers": [{"restart_count": 0}],
            },
        ],
    }


def run_detector(deployment, *, resolved_incident=None):
    calls = {
        "observed": [],
        "resolved": [],
        "events": [],
    }

    def get_status(namespace, deployment_name):
        return deployment

    def observe_incident(**kwargs):
        calls["observed"].append(kwargs)
        return {"incident_id": 101, "status": "OPEN"}

    def resolve_incident(**kwargs):
        calls["resolved"].append(kwargs)
        return resolved_incident

    def record_event(**kwargs):
        calls["events"].append(kwargs)

    result = detect_deployment_incident(
        namespace="production",
        deployment_name="api",
        get_deployment_status=get_status,
        observe_incident_fn=observe_incident,
        record_event_fn=record_event,
        resolve_incident_fn=resolve_incident,
    )

    return result, calls


def test_healthy_deployment_attempts_resolution_without_observing_incident():
    result, calls = run_detector(make_deployment())

    assert result["incident_detected"] is False
    assert result["classification"] == "HEALTHY"
    assert result["evidence"]["reasons"] == []
    assert len(calls["resolved"]) == 1
    assert calls["observed"] == []
    assert calls["events"] == []


def test_ready_replicas_below_desired_detects_degradation():
    result, calls = run_detector(
        make_deployment(ready=1, available=1)
    )

    assert result["incident_detected"] is True
    assert result["classification"] == "DEPLOYMENT_DEGRADED"
    assert "READY_REPLICAS_BELOW_DESIRED" in result["evidence"]["reasons"]
    assert "AVAILABLE_REPLICAS_BELOW_DESIRED" in result["evidence"]["reasons"]
    assert len(calls["observed"]) == 1
    assert calls["resolved"] == []


def test_unready_pod_is_included_in_incident_evidence():
    pods = [
        {
            "name": "api-pod-1",
            "phase": "Running",
            "ready": False,
            "containers": [{"restart_count": 1}],
        }
    ]

    result, calls = run_detector(
        make_deployment(ready=1, available=1, pods=pods)
    )

    assert result["incident_detected"] is True
    assert "UNHEALTHY_PODS_PRESENT" in result["evidence"]["reasons"]
    assert result["evidence"]["unhealthy_pods"][0]["name"] == "api-pod-1"
    assert len(calls["observed"]) == 1


def test_crash_loop_detected_at_five_restarts():
    pods = [
        {
            "name": "api-pod-1",
            "phase": "Running",
            "ready": True,
            "containers": [{"restart_count": 5}],
        }
    ]

    result, _ = run_detector(
        make_deployment(pods=pods)
    )

    assert result["incident_detected"] is True
    assert result["evidence"]["max_restart_count"] == 5
    assert result["evidence"]["crash_loop_detected"] is True
    assert "CRASH_LOOP_DETECTED" in result["evidence"]["reasons"]


def test_successful_resolution_records_healthy_event():
    resolved = {
        "incident_id": 101,
        "status": "RESOLVED",
    }

    result, calls = run_detector(
        make_deployment(),
        resolved_incident=resolved,
    )

    assert result["incident_detected"] is False
    assert result["incident"] == resolved
    assert len(calls["events"]) == 1
    assert calls["events"][0]["event_type"] == "KUBERNETES_DEPLOYMENT_HEALTHY"
    assert calls["events"][0]["details"]["resolved_incident_id"] == 101


def test_blocked_resolution_does_not_record_healthy_event():
    blocked = {
        "incident_id": 101,
        "status": "OPEN",
        "resolution_blocked": True,
    }

    result, calls = run_detector(
        make_deployment(),
        resolved_incident=blocked,
    )

    assert result["resolution_blocked"] is True
    assert calls["events"] == []
