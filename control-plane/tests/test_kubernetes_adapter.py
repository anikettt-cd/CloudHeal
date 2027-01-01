import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from kubernetes.client.rest import ApiException

from cloudheal_control_plane.infrastructure.kubernetes_deployments import (
    create_deployment as kd_create_deployment,
    delete_deployment as kd_delete_deployment,
    delete_service as kd_delete_service,
    ensure_namespace as kd_ensure_namespace,
)
from cloudheal_control_plane.infrastructure.kubernetes_adapter import (
    DEFAULT_KUBECONFIG_PATH,
    _load_kubernetes_config,
    _resolve_kubeconfig_path,
    get_deployment_status,
)
from cloudheal_control_plane.providers.kubernetes import client as kube_client
from cloudheal_control_plane.providers.kubernetes.adapter import (
    get_deployment_advisory_evidence,
    restart_deployment as restart_deployment_with_marker,
)
from cloudheal_control_plane.providers.kubernetes.discovery import (
    KubernetesApiError,
    KubernetesTimeoutError,
)


def test_resolve_kubeconfig_defaults_to_cloudheal_file(monkeypatch):
    monkeypatch.delenv("KUBECONFIG", raising=False)

    assert _resolve_kubeconfig_path() == str(DEFAULT_KUBECONFIG_PATH)


def test_resolve_kubeconfig_honors_single_path(monkeypatch):
    monkeypatch.setenv("KUBECONFIG", "/tmp/cloudheal-kubeconfig")

    assert _resolve_kubeconfig_path() == "/tmp/cloudheal-kubeconfig"


def test_resolve_kubeconfig_preserves_multi_path_value(monkeypatch):
    monkeypatch.setenv("KUBECONFIG", "/tmp/first:/tmp/second")

    assert _resolve_kubeconfig_path() == "/tmp/first:/tmp/second"


def test_mutation_identities_require_distinct_kubeconfigs(monkeypatch):
    from kubernetes import config

    monkeypatch.setenv(
        "CLOUDHEAL_DISCOVERY_KUBECONFIG",
        "/tmp/cloudheal-readonly",
    )
    monkeypatch.setenv(
        "CLOUDHEAL_RECOVERY_KUBECONFIG",
        "/tmp/cloudheal-readonly",
    )

    with pytest.raises(config.ConfigException):
        kube_client.resolve_kubeconfig_path("recovery")

    monkeypatch.setenv(
        "CLOUDHEAL_RECOVERY_KUBECONFIG",
        "/tmp/cloudheal-recovery",
    )
    assert (
        kube_client.resolve_kubeconfig_path("recovery")
        == "/tmp/cloudheal-recovery"
    )


def test_mutation_identity_cannot_reuse_one_file_from_multi_path_discovery(
    monkeypatch,
):
    from kubernetes import config

    monkeypatch.setenv(
        "CLOUDHEAL_DISCOVERY_KUBECONFIG",
        os.pathsep.join(("/tmp/cloudheal-readonly", "/tmp/cloudheal-extra")),
    )
    monkeypatch.setenv(
        "CLOUDHEAL_RECOVERY_KUBECONFIG",
        "/tmp/cloudheal-extra",
    )

    with pytest.raises(config.ConfigException):
        kube_client.resolve_kubeconfig_path("recovery")


def test_admin_identity_is_required_for_workload_mutations(monkeypatch):
    from kubernetes import config

    monkeypatch.delenv("CLOUDHEAL_ADMIN_KUBECONFIG", raising=False)
    with pytest.raises(config.ConfigException):
        kube_client.resolve_kubeconfig_path("admin")


def _deployment_objects(event_count=2):
    deployment = SimpleNamespace(
        metadata=SimpleNamespace(
            name="web",
            namespace="apps",
            uid="deployment-uid",
            generation=8,
            resource_version="version-1",
        ),
        spec=SimpleNamespace(
            replicas=3,
            selector=SimpleNamespace(
                match_labels={"app": "web"},
                match_expressions=[],
            ),
        ),
        status=SimpleNamespace(
            observed_generation=8,
            replicas=3,
            ready_replicas=2,
            available_replicas=2,
            updated_replicas=3,
            conditions=[],
        ),
    )
    replica_sets = [
        SimpleNamespace(
            metadata=SimpleNamespace(
                name="web-rs",
                namespace="apps",
                uid="replicaset-uid",
                labels={"app": "web"},
                owner_references=[
                    SimpleNamespace(
                        kind="Deployment",
                        uid="deployment-uid",
                        controller=True,
                    )
                ],
            )
        ),
        SimpleNamespace(
            metadata=SimpleNamespace(
                name="other-rs",
                namespace="apps",
                uid="other-replicaset-uid",
                labels={"app": "web"},
                owner_references=[
                    SimpleNamespace(
                        kind="Deployment",
                        uid="other-deployment-uid",
                        controller=True,
                    )
                ],
            )
        ),
    ]
    pods = [
        SimpleNamespace(
            metadata=SimpleNamespace(
                name="web-pod",
                namespace="apps",
                uid="pod-uid",
                deletion_timestamp=None,
                labels={"app": "web"},
                owner_references=[
                    SimpleNamespace(
                        kind="ReplicaSet",
                        uid="replicaset-uid",
                        controller=True,
                    )
                ],
            ),
            status=SimpleNamespace(
                phase="Running",
                container_statuses=[
                    SimpleNamespace(
                        name="web",
                        ready=True,
                        restart_count=1,
                    )
                ],
            ),
        ),
        SimpleNamespace(
            metadata=SimpleNamespace(
                name="web-pod",
                namespace="apps",
                uid="unrelated-pod-uid",
                labels={"app": "web"},
                owner_references=[
                    SimpleNamespace(
                        kind="ReplicaSet",
                        uid="other-replicaset-uid",
                        controller=True,
                    )
                ],
            ),
            status=SimpleNamespace(phase="Running", container_statuses=[]),
        ),
    ]
    events = [
        {
            "namespace": "apps",
            "type": "Warning",
            "reason": f"Event{index}",
            "message": f"message {index}",
            "count": 1,
            "timestamp": f"2027-01-01T00:00:{index:02d}Z",
            "involved_object": {
                "kind": "Pod",
                "name": "web-pod",
                "namespace": "apps",
                "uid": "pod-uid",
            },
            "partial": False,
        }
        for index in range(event_count)
    ]
    events.append(
        {
            "namespace": "apps",
            "type": "Warning",
            "reason": "OldPodEvent",
            "message": "same name, different object UID",
            "count": 1,
            "timestamp": "2026-12-31T23:59:59Z",
            "involved_object": {
                "kind": "Pod",
                "name": "web-pod",
                "namespace": "apps",
                "uid": "unrelated-pod-uid",
            },
            "partial": False,
        }
    )
    return deployment, replica_sets, pods, events


def _run_advisory_snapshot(
    monkeypatch,
    events=None,
    replica_sets=None,
    config_roles=None,
    api_calls=None,
    deletion_timestamp=None,
):
    from cloudheal_control_plane.providers.kubernetes import adapter

    deployment, default_replica_sets, pods, default_events = _deployment_objects()
    pods[0].metadata.deletion_timestamp = deletion_timestamp
    apps_api = SimpleNamespace(
        read_namespaced_deployment=lambda **kwargs: (
            api_calls.append("deployment-read")
            if api_calls is not None
            else None
        )
        or deployment,
        list_namespaced_replica_set=lambda **kwargs: SimpleNamespace(
            items=replica_sets or default_replica_sets,
            metadata=SimpleNamespace(_continue=None),
        ),
    )
    core_api = SimpleNamespace(
        list_namespaced_pod=lambda **kwargs: SimpleNamespace(
            items=pods,
            metadata=SimpleNamespace(_continue=None),
        )
    )
    monkeypatch.setattr(
        adapter,
        "_load_kubernetes_config",
        lambda role: config_roles.append(role)
        if config_roles is not None
        else None,
    )
    monkeypatch.setattr(adapter.client, "AppsV1Api", lambda: apps_api)
    monkeypatch.setattr(adapter.client, "CoreV1Api", lambda: core_api)
    monkeypatch.setattr(
        adapter,
        "list_events",
        lambda namespace: default_events if events is None else events,
    )
    return get_deployment_advisory_evidence("apps", "web")


def test_advisory_snapshot_verifies_deployment_replicaset_pod_ownership(
    monkeypatch,
):
    roles = []
    api_calls = []
    snapshot = _run_advisory_snapshot(
        monkeypatch,
        config_roles=roles,
        api_calls=api_calls,
    )

    assert roles == ["discovery"]
    assert api_calls == ["deployment-read", "deployment-read"]
    assert snapshot["deployment_unchanged_during_collection"] is True
    assert snapshot["deployment"]["uid"] == "deployment-uid"
    assert [pod["uid"] for pod in snapshot["pods"]] == ["pod-uid"]
    assert snapshot["pods"][0]["replicaset_uid"] == "replicaset-uid"
    assert [event["involved_object"]["uid"] for event in snapshot["events"]] == [
        "pod-uid",
        "pod-uid",
    ]
    assert snapshot["partial"] is False


def test_advisory_pod_deletion_timestamp_is_iso_formatted(monkeypatch):
    deletion_timestamp = datetime(2027, 1, 2, 0, 30, tzinfo=timezone.utc)

    snapshot = _run_advisory_snapshot(
        monkeypatch,
        deletion_timestamp=deletion_timestamp,
    )

    assert snapshot["pods"][0]["deletion_timestamp"] == (
        deletion_timestamp.isoformat()
    )


def test_advisory_snapshot_limits_relevant_events_and_reports_omissions(
    monkeypatch,
):
    _, _, _, events = _deployment_objects(event_count=5)

    snapshot = _run_advisory_snapshot(monkeypatch, events=events)

    assert len(snapshot["events"]) == 3
    assert [event["source_index"] for event in snapshot["events"]] == [0, 1, 2]
    assert snapshot["event_selection"] == {
        "candidate_count": 5,
        "included_count": 3,
        "omitted_relevant_count": 2,
        "ambiguous_count": 0,
    }
    assert snapshot["partial"] is True
    assert "event_limit" in snapshot["errors"]


def test_advisory_snapshot_marks_failed_event_collection_partial(monkeypatch):
    from cloudheal_control_plane.providers.kubernetes import adapter

    deployment, replica_sets, pods, _ = _deployment_objects()
    apps_api = SimpleNamespace(
        read_namespaced_deployment=lambda **kwargs: deployment,
        list_namespaced_replica_set=lambda **kwargs: SimpleNamespace(
            items=replica_sets,
            metadata=SimpleNamespace(_continue=None),
        ),
    )
    core_api = SimpleNamespace(
        list_namespaced_pod=lambda **kwargs: SimpleNamespace(
            items=pods,
            metadata=SimpleNamespace(_continue=None),
        )
    )
    monkeypatch.setattr(adapter, "_load_kubernetes_config", lambda role: None)
    monkeypatch.setattr(adapter.client, "AppsV1Api", lambda: apps_api)
    monkeypatch.setattr(adapter.client, "CoreV1Api", lambda: core_api)
    monkeypatch.setattr(
        adapter,
        "list_events",
        lambda namespace: (_ for _ in ()).throw(KubernetesTimeoutError()),
    )

    snapshot = get_deployment_advisory_evidence("apps", "web")

    assert snapshot["events"] == []
    assert snapshot["partial"] is True
    assert snapshot["errors"]["events"] == (
        "Workload events could not be collected"
    )


def test_advisory_snapshot_marks_deployment_changes_during_collection(
    monkeypatch,
):
    from cloudheal_control_plane.providers.kubernetes import adapter

    deployment, replica_sets, pods, events = _deployment_objects()
    changed_deployment = SimpleNamespace(
        metadata=SimpleNamespace(
            name="web",
            namespace="apps",
            uid="deployment-uid",
            generation=9,
            resource_version="version-2",
        ),
        spec=deployment.spec,
        status=deployment.status,
    )
    deployment_reads = iter((deployment, changed_deployment))
    apps_api = SimpleNamespace(
        read_namespaced_deployment=lambda **kwargs: next(deployment_reads),
        list_namespaced_replica_set=lambda **kwargs: SimpleNamespace(
            items=replica_sets,
            metadata=SimpleNamespace(_continue=None),
        ),
    )
    core_api = SimpleNamespace(
        list_namespaced_pod=lambda **kwargs: SimpleNamespace(
            items=pods,
            metadata=SimpleNamespace(_continue=None),
        )
    )
    monkeypatch.setattr(adapter, "_load_kubernetes_config", lambda role: None)
    monkeypatch.setattr(adapter.client, "AppsV1Api", lambda: apps_api)
    monkeypatch.setattr(adapter.client, "CoreV1Api", lambda: core_api)
    monkeypatch.setattr(adapter, "list_events", lambda namespace: events)

    snapshot = get_deployment_advisory_evidence("apps", "web")

    assert snapshot["deployment_unchanged_during_collection"] is False
    assert snapshot["partial"] is True
    assert snapshot["errors"]["snapshot"] == (
        "Deployment changed during advisory evidence collection"
    )


def test_advisory_snapshot_does_not_match_an_event_by_name_without_uid(
    monkeypatch,
):
    _, _, _, events = _deployment_objects(event_count=1)
    events[0]["involved_object"]["uid"] = None

    snapshot = _run_advisory_snapshot(monkeypatch, events=events)

    assert snapshot["events"] == []
    assert snapshot["partial"] is True
    assert snapshot["event_selection"]["ambiguous_count"] == 1


def test_unrelated_event_with_incomplete_identity_does_not_mark_partial(
    monkeypatch,
):
    events = [
        {
            "namespace": "apps",
            "type": "Normal",
            "reason": "NodeUpdated",
            "message": "A cluster node was updated.",
            "count": 1,
            "timestamp": "2027-01-01T00:00:00Z",
            "involved_object": {
                "kind": "Node",
                "name": "worker-1",
                "namespace": None,
                "uid": None,
            },
            "partial": False,
        }
    ]

    snapshot = _run_advisory_snapshot(monkeypatch, events=events)

    assert snapshot["events"] == []
    assert snapshot["event_selection"]["ambiguous_count"] == 0
    assert snapshot["partial"] is False


def test_potentially_relevant_event_without_uid_marks_partial(monkeypatch):
    events = [
        {
            "namespace": "apps",
            "type": "Warning",
            "reason": "BackOff",
            "message": "A target Pod is restarting.",
            "count": 1,
            "timestamp": "2027-01-01T00:00:00Z",
            "involved_object": {
                "kind": "Pod",
                "name": "web-pod",
                "namespace": None,
                "uid": None,
            },
            "partial": False,
        }
    ]

    snapshot = _run_advisory_snapshot(monkeypatch, events=events)

    assert snapshot["events"] == []
    assert snapshot["event_selection"]["ambiguous_count"] == 1
    assert snapshot["partial"] is True


@pytest.mark.parametrize(
    ("field", "mismatched_value"),
    [
        ("kind", "ReplicaSet"),
        ("name", "different-pod"),
        ("namespace", "other-namespace"),
    ],
)
def test_matching_uid_with_mismatched_identity_is_excluded_and_partial(
    monkeypatch,
    field,
    mismatched_value,
):
    _, _, _, events = _deployment_objects(event_count=1)
    events[0]["involved_object"][field] = mismatched_value

    snapshot = _run_advisory_snapshot(monkeypatch, events=events)

    assert snapshot["events"] == []
    assert snapshot["event_selection"]["ambiguous_count"] == 1
    assert snapshot["partial"] is True


@patch(
    "cloudheal_control_plane.providers.kubernetes.client.config."
    "new_client_from_config"
)
def test_mutation_client_uses_its_separate_kubeconfig(mock_new_client, monkeypatch):
    monkeypatch.setenv(
        "CLOUDHEAL_DISCOVERY_KUBECONFIG",
        "/tmp/cloudheal-readonly",
    )
    monkeypatch.setenv(
        "CLOUDHEAL_RECOVERY_KUBECONFIG",
        "/tmp/cloudheal-recovery",
    )

    result = kube_client.new_kubernetes_api_client("recovery")

    assert result is mock_new_client.return_value
    mock_new_client.assert_called_once_with(
        config_file="/tmp/cloudheal-recovery",
        persist_config=False,
    )


@patch("cloudheal_control_plane.infrastructure.kubernetes_adapter.config.load_kube_config")
def test_load_kubernetes_config_does_not_persist(mock_load_kube_config, monkeypatch):
    monkeypatch.setenv("KUBECONFIG", "/tmp/cloudheal-kubeconfig")

    _load_kubernetes_config()

    mock_load_kube_config.assert_called_once_with(
        config_file="/tmp/cloudheal-kubeconfig",
        persist_config=False,
    )


@patch("cloudheal_control_plane.infrastructure.kubernetes_adapter.config.load_kube_config")
def test_load_kubernetes_config_propagates_invalid_config(mock_load_kube_config, monkeypatch):
    from kubernetes import config

    monkeypatch.delenv("KUBECONFIG", raising=False)
    mock_load_kube_config.side_effect = config.ConfigException("bad kubeconfig")

    with pytest.raises(config.ConfigException):
        _load_kubernetes_config()


@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.CoreV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.AppsV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments._load_kubernetes_config")
def test_delete_deployment_helper_calls_kubernetes_api(mock_load, mock_apps, mock_core):
    mock_core.return_value.read_namespaced_service.side_effect = ApiException(
        status=404,
        reason="Not Found",
    )

    result = kd_delete_deployment(namespace="cloudheal-test", name="demo-web")

    assert result == {
        "namespace": "cloudheal-test",
        "deployment": "demo-web",
        "deleted": True,
    }
    mock_apps.return_value.delete_namespaced_deployment.assert_called_once_with(
        name="demo-web",
        namespace="cloudheal-test",
        _request_timeout=(5, 20),
    )
    mock_core.return_value.read_namespaced_service.assert_called_once_with(
        name="demo-web",
        namespace="cloudheal-test",
        _request_timeout=(5, 20),
    )


@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.AppsV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments._load_kubernetes_config")
def test_delete_deployment_helper_missing_deployment(mock_load, mock_apps):
    mock_apps.return_value.delete_namespaced_deployment.side_effect = ApiException(
        status=404,
        reason="Not Found",
    )

    with pytest.raises(ApiException) as exc_info:
        kd_delete_deployment(namespace="cloudheal-test", name="missing")

    assert exc_info.value.status == 404


@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.AppsV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments._load_kubernetes_config")
def test_delete_deployment_helper_api_error(mock_load, mock_apps):
    mock_apps.return_value.delete_namespaced_deployment.side_effect = ApiException(
        status=500,
        reason="Internal Server Error",
    )

    with pytest.raises(ApiException) as exc_info:
        kd_delete_deployment(namespace="cloudheal-test", name="demo-web")

    assert exc_info.value.status == 500


@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.CoreV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments._load_kubernetes_config")
def test_delete_service_helper_deletes_owned_service(mock_load, mock_core):
    mock_core.return_value.read_namespaced_service.return_value = SimpleNamespace(
        metadata=SimpleNamespace(
            labels={"cloudheal.io/managed-by": "cloudheal"},
            annotations={"cloudheal.io/managed-by": "cloudheal"},
        )
    )

    result = kd_delete_service(namespace="cloudheal-test", name="demo-web")

    assert result == {
        "namespace": "cloudheal-test",
        "service": "demo-web",
        "deleted": True,
    }
    mock_core.return_value.delete_namespaced_service.assert_called_once_with(
        name="demo-web",
        namespace="cloudheal-test",
        _request_timeout=(5, 20),
    )



@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.CoreV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments._load_kubernetes_config")
def test_delete_service_helper_missing_service_is_idempotent(mock_load, mock_core):
    mock_core.return_value.read_namespaced_service.side_effect = ApiException(
        status=404,
        reason="Not Found",
    )

    result = kd_delete_service(namespace="cloudheal-test", name="missing")

    assert result == {
        "namespace": "cloudheal-test",
        "service": "missing",
        "deleted": True,
    }
    mock_core.return_value.delete_namespaced_service.assert_not_called()



@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.CoreV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments._load_kubernetes_config")
def test_delete_service_helper_propagates_unexpected_delete_failure(mock_load, mock_core):
    mock_core.return_value.read_namespaced_service.return_value = SimpleNamespace(
        metadata=SimpleNamespace(
            labels={"cloudheal.io/managed-by": "cloudheal"},
            annotations=None,
        )
    )
    mock_core.return_value.delete_namespaced_service.side_effect = ApiException(
        status=500,
        reason="Internal Server Error",
    )

    with pytest.raises(ApiException) as exc_info:
        kd_delete_service(namespace="cloudheal-test", name="demo-web")

    assert exc_info.value.status == 500



@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.CoreV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments._load_kubernetes_config")
def test_delete_service_helper_does_not_trust_alternative_marker(mock_load, mock_core):
    mock_core.return_value.read_namespaced_service.return_value = SimpleNamespace(
        metadata=SimpleNamespace(
            labels=None,
            annotations={"cloudheal.io/managed-by": "cloudheal"},
        )
    )

    result = kd_delete_service(namespace="cloudheal-test", name="demo-web")

    assert result == {
        "namespace": "cloudheal-test",
        "service": "demo-web",
        "deleted": False,
        "reason": "not_owned",
    }
    mock_core.return_value.delete_namespaced_service.assert_not_called()


@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.CoreV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments._load_kubernetes_config")
def test_delete_service_helper_does_not_trust_owner_reference(mock_load, mock_core):
    mock_core.return_value.read_namespaced_service.return_value = SimpleNamespace(
        metadata=SimpleNamespace(
            labels=None,
            annotations=None,
            ownerReferences=[
                SimpleNamespace(kind="Deployment", name="demo-web")
            ],
        )
    )

    result = kd_delete_service(namespace="cloudheal-test", name="demo-web")

    assert result == {
        "namespace": "cloudheal-test",
        "service": "demo-web",
        "deleted": False,
        "reason": "not_owned",
    }
    mock_core.return_value.delete_namespaced_service.assert_not_called()




@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.CoreV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments._load_kubernetes_config")
def test_delete_service_helper_protects_unowned_service(mock_load, mock_core):
    mock_core.return_value.read_namespaced_service.return_value = SimpleNamespace(
        metadata=SimpleNamespace(labels={"app": "demo-web"}, annotations=None)
    )

    result = kd_delete_service(namespace="cloudheal-test", name="demo-web")

    assert result == {
        "namespace": "cloudheal-test",
        "service": "demo-web",
        "deleted": False,
        "reason": "not_owned",
    }
    mock_core.return_value.delete_namespaced_service.assert_not_called()





@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.CoreV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.AppsV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments._load_kubernetes_config")
def test_delete_deployment_helper_cleans_up_owned_service(mock_load, mock_apps, mock_core):
    mock_core.return_value.read_namespaced_service.return_value = SimpleNamespace(
        metadata=SimpleNamespace(
            labels={"cloudheal.io/managed-by": "cloudheal"},
            annotations=None,
        )
    )

    result = kd_delete_deployment(namespace="cloudheal-test", name="demo-web")

    assert result == {
        "namespace": "cloudheal-test",
        "deployment": "demo-web",
        "deleted": True,
    }
    mock_apps.return_value.delete_namespaced_deployment.assert_called_once_with(
        name="demo-web",
        namespace="cloudheal-test",
        _request_timeout=(5, 20),
    )
    mock_core.return_value.delete_namespaced_service.assert_called_once_with(
        name="demo-web",
        namespace="cloudheal-test",
        _request_timeout=(5, 20),
    )



@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.CoreV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.AppsV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments._load_kubernetes_config")
def test_delete_deployment_helper_propagates_service_deletion_failure(

    mock_load, mock_apps, mock_core
):
    mock_core.return_value.read_namespaced_service.return_value = SimpleNamespace(
        metadata=SimpleNamespace(
            labels={"cloudheal.io/managed-by": "cloudheal"},
            annotations=None,
        )
    )
    mock_core.return_value.delete_namespaced_service.side_effect = ApiException(
        status=500,
        reason="Internal Server Error",
    )

    with pytest.raises(ApiException) as exc_info:
        kd_delete_deployment(namespace="cloudheal-test", name="demo-web")

    assert exc_info.value.status == 500
    mock_apps.return_value.delete_namespaced_deployment.assert_called_once_with(
        name="demo-web",
        namespace="cloudheal-test",
        _request_timeout=(5, 20),
    )
    mock_core.return_value.delete_namespaced_service.assert_called_once_with(
        name="demo-web",
        namespace="cloudheal-test",
        _request_timeout=(5, 20),
    )


@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.CoreV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.AppsV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments._load_kubernetes_config")
def test_delete_deployment_helper_protects_unowned_service(
    mock_load, mock_apps, mock_core
):
    mock_core.return_value.read_namespaced_service.return_value = SimpleNamespace(
        metadata=SimpleNamespace(labels={"app": "demo-web"}, annotations=None)
    )

    result = kd_delete_deployment(namespace="cloudheal-test", name="demo-web")

    assert result == {
        "namespace": "cloudheal-test",
        "deployment": "demo-web",
        "deleted": True,
    }
    mock_core.return_value.delete_namespaced_service.assert_not_called()


@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.CoreV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments._load_kubernetes_config")
def test_ensure_namespace_handles_creation_race(mock_load, mock_core):
    mock_core.return_value.read_namespace.side_effect = ApiException(
        status=404,
        reason="Not Found",
    )
    mock_core.return_value.create_namespace.side_effect = ApiException(
        status=409,
        reason="Conflict",
    )

    result = kd_ensure_namespace("cloudheal-test")

    assert result == {"namespace": "cloudheal-test", "created": False}


@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments.client.CoreV1Api")
@patch("cloudheal_control_plane.infrastructure.kubernetes_deployments._load_kubernetes_config")
def test_ensure_namespace_propagates_unexpected_create_error(mock_load, mock_core):
    mock_core.return_value.read_namespace.side_effect = ApiException(
        status=404,
        reason="Not Found",
    )
    mock_core.return_value.create_namespace.side_effect = ApiException(
        status=500,
        reason="Internal Server Error",
    )

    with pytest.raises(ApiException) as exc_info:
        kd_ensure_namespace("cloudheal-test")

    assert exc_info.value.status == 500


def test_kubernetes_name_validation_rejects_invalid_values():
    from cloudheal_control_plane.infrastructure.kubernetes_deployments import _name

    with pytest.raises(ValueError):
        _name("Invalid Name", "name")
    with pytest.raises(ValueError):
        _name("", "name")
    with pytest.raises(ValueError):
        _name("a" * 254, "name")
    with pytest.raises(ValueError):
        _name("bad_namespace", "namespace", namespace=True)

    assert _name("  demo-web  ", "name") == "demo-web"
    assert _name("cloudheal-test", "namespace", namespace=True) == "cloudheal-test"


def make_container_status(
    name="nginx",
    ready=True,
    restart_count=0,
    state="running",
):
    container_state = SimpleNamespace(
        running=object() if state == "running" else None,
        waiting=object() if state == "waiting" else None,
        terminated=object() if state == "terminated" else None,
    )

    return SimpleNamespace(
        name=name,
        ready=ready,
        restart_count=restart_count,
        state=container_state,
    )


def make_pod(
    name="nginx-pod",
    phase="Running",
    ready=True,
    restart_count=0,
    deletion_timestamp=None,
):
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name,
            deletion_timestamp=deletion_timestamp,
        ),
        spec=SimpleNamespace(node_name="test-node"),
        status=SimpleNamespace(
            phase=phase,
            pod_ip="10.244.0.5",
            container_statuses=[
                make_container_status(
                    ready=ready,
                    restart_count=restart_count,
                )
            ],
        ),
    )


def make_deployment():
    return SimpleNamespace(
        spec=SimpleNamespace(
            replicas=1,
            selector=SimpleNamespace(
                match_labels={"app": "nginx"},
            ),
        ),
        status=SimpleNamespace(
            replicas=1,
            ready_replicas=1,
            available_replicas=1,
            conditions=[
                SimpleNamespace(
                    type="Available",
                    status="True",
                    reason="MinimumReplicasAvailable",
                    message="Deployment is available",
                )
            ],
        ),
    )


@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.client.CoreV1Api"
)
@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.client.AppsV1Api"
)
@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.config.load_kube_config"
)
def test_healthy_deployment(mock_config, mock_apps, mock_core):
    mock_apps.return_value.read_namespaced_deployment.return_value = (
        make_deployment()
    )
    mock_core.return_value.list_namespaced_pod.return_value = SimpleNamespace(
        items=[make_pod()]
    )

    result = get_deployment_status(
        namespace="cloudheal-test",
        name="nginx-test",
    )

    assert result["namespace"] == "cloudheal-test"
    assert result["deployment"] == "nginx-test"
    assert result["desired_replicas"] == 1
    assert result["replicas"] == 1
    assert result["ready_replicas"] == 1
    assert result["available_replicas"] == 1
    assert result["pods"][0]["ready"] is True
    assert result["pods"][0]["terminating"] is False
    assert result["pods"][0]["containers"][0]["state"] == "running"

    mock_config.assert_called_once()
    mock_apps.return_value.read_namespaced_deployment.assert_called_once_with(
        name="nginx-test",
        namespace="cloudheal-test",
        _request_timeout=(5, 20),
    )


@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.client.CoreV1Api"
)
@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.client.AppsV1Api"
)
@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.config.load_kube_config"
)
def test_deployment_status_exposes_pod_deletion_timestamp(
    mock_config,
    mock_apps,
    mock_core,
):
    deletion_timestamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    mock_apps.return_value.read_namespaced_deployment.return_value = (
        make_deployment()
    )
    mock_core.return_value.list_namespaced_pod.return_value = SimpleNamespace(
        items=[make_pod(deletion_timestamp=deletion_timestamp)]
    )

    result = get_deployment_status(
        namespace="cloudheal-test",
        name="nginx-test",
    )

    assert result["pods"][0]["terminating"] is True


@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.client.CoreV1Api"
)
@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.client.AppsV1Api"
)
@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.config.load_kube_config"
)
def test_deployment_pod_listing_is_paginated(
    mock_config,
    mock_apps,
    mock_core,
):
    mock_apps.return_value.read_namespaced_deployment.return_value = (
        make_deployment()
    )
    mock_core.return_value.list_namespaced_pod.side_effect = [
        SimpleNamespace(
            items=[make_pod()],
            metadata=SimpleNamespace(_continue="next-page"),
        ),
        SimpleNamespace(items=[make_pod()], metadata=SimpleNamespace(_continue="")),
    ]

    result = get_deployment_status("cloudheal-test", "nginx-test")

    assert len(result["pods"]) == 2
    pod_calls = mock_core.return_value.list_namespaced_pod.call_args_list
    assert len(pod_calls) == 2
    assert pod_calls[0].kwargs["limit"] == 100
    assert pod_calls[0].kwargs["_request_timeout"] == (5, 20)
    assert "_continue" not in pod_calls[0].kwargs
    assert pod_calls[1].kwargs["_continue"] == "next-page"


@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.client.CoreV1Api"
)
@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.client.AppsV1Api"
)
@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.config.load_kube_config"
)
def test_deployment_pod_listing_fails_closed_at_page_limit(
    mock_config,
    mock_apps,
    mock_core,
    monkeypatch,
):
    from cloudheal_control_plane.providers.kubernetes import discovery

    monkeypatch.setattr(discovery, "MAX_KUBERNETES_LIST_PAGES", 1)
    mock_apps.return_value.read_namespaced_deployment.return_value = (
        make_deployment()
    )
    mock_core.return_value.list_namespaced_pod.return_value = SimpleNamespace(
        items=[make_pod()],
        metadata=SimpleNamespace(_continue="next-page"),
    )

    with pytest.raises(KubernetesApiError, match="page limit"):
        get_deployment_status("cloudheal-test", "nginx-test")


@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.client.CoreV1Api"
)
@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.client.AppsV1Api"
)
@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.config.load_kube_config"
)
def test_unready_pod_reports_restart_count(mock_config, mock_apps, mock_core):
    mock_apps.return_value.read_namespaced_deployment.return_value = (
        make_deployment()
    )
    mock_core.return_value.list_namespaced_pod.return_value = SimpleNamespace(
        items=[
            make_pod(
                phase="Running",
                ready=False,
                restart_count=3,
            )
        ]
    )

    result = get_deployment_status(
        namespace="cloudheal-test",
        name="nginx-test",
    )

    pod = result["pods"][0]

    assert pod["phase"] == "Running"
    assert pod["ready"] is False
    assert pod["containers"][0]["ready"] is False
    assert pod["containers"][0]["restart_count"] == 3


@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.client.CoreV1Api"
)
@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.client.AppsV1Api"
)
@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.config.load_kube_config"
)
def test_deployment_without_pods(mock_config, mock_apps, mock_core):
    mock_apps.return_value.read_namespaced_deployment.return_value = (
        make_deployment()
    )
    mock_core.return_value.list_namespaced_pod.return_value = SimpleNamespace(
        items=[]
    )

    result = get_deployment_status(
        namespace="cloudheal-test",
        name="nginx-test",
    )

    assert result["desired_replicas"] == 1
    assert result["pods"] == []


@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.client.AppsV1Api"
)
@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.config.load_kube_config"
)
def test_missing_deployment_raises_api_exception(mock_config, mock_apps):
    mock_apps.return_value.read_namespaced_deployment.side_effect = ApiException(
        status=404,
        reason="Not Found",
    )

    with pytest.raises(ApiException) as exc_info:
        get_deployment_status(
            namespace="cloudheal-test",
            name="missing-deployment",
        )

    assert exc_info.value.status == 404


@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.client.AppsV1Api"
)
@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.config.load_kube_config"
)
def test_kubernetes_api_failure_is_propagated(mock_config, mock_apps):
    mock_apps.return_value.read_namespaced_deployment.side_effect = ApiException(
        status=500,
        reason="Internal Server Error",
    )

    with pytest.raises(ApiException) as exc_info:
        get_deployment_status(
            namespace="cloudheal-test",
            name="nginx-test",
        )

    assert exc_info.value.status == 500


@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.client.CoreV1Api"
)
@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.client.AppsV1Api"
)
@patch(
    "cloudheal_control_plane.infrastructure.kubernetes_adapter.config.load_kube_config"
)
def test_deployment_with_empty_selector_does_not_list_all_pods(mock_config, mock_apps, mock_core):
    deployment = SimpleNamespace(
        spec=SimpleNamespace(
            replicas=1,
            selector=SimpleNamespace(match_labels={}),
        ),
        status=SimpleNamespace(
            ready_replicas=1,
            available_replicas=1,
            conditions=[],
        ),
    )
    mock_apps.return_value.read_namespaced_deployment.return_value = deployment

    result = get_deployment_status(namespace="cloudheal-test", name="nginx-test")

    assert result["pods"] == []
    mock_core.return_value.list_namespaced_pod.assert_not_called()


@patch(
    "cloudheal_control_plane.providers.kubernetes.adapter.client.AppsV1Api"
)
@patch(
    "cloudheal_control_plane.providers.kubernetes.adapter._load_kubernetes_config"
)
def test_restart_uses_the_durable_attempt_marker(mock_load, mock_apps):
    restart_marker = "cloudheal-recovery-314"

    result = restart_deployment_with_marker(
        namespace="cloudheal-test",
        name="nginx-test",
        restart_marker=restart_marker,
    )

    assert result["accepted"] is True
    assert result["restarted_at"] == restart_marker
    mock_apps.return_value.patch_namespaced_deployment.assert_called_once_with(
        name="nginx-test",
        namespace="cloudheal-test",
        body={
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {
                            "cloudheal.io/restarted-at": restart_marker,
                        }
                    }
                }
            }
        },
        _request_timeout=(5, 20),
    )
