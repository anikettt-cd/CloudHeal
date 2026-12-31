
from kubernetes import client, config
from kubernetes.client.rest import ApiException

from . import client as kubernetes_client
from .discovery import _list_all_pages
from .validation import (
    DNS_LABEL_RE as _DNS_LABEL_RE,
    DNS_SUBDOMAIN_RE as _DNS_SUBDOMAIN_RE,
    validate_name,
)


DEFAULT_KUBECONFIG_PATH = kubernetes_client.DEFAULT_KUBECONFIG_PATH


def _resolve_kubeconfig_path() -> str:
    """Backward-compatible kubeconfig path resolver."""
    return kubernetes_client.resolve_kubeconfig_path()


def _load_kubernetes_config(role: str = "discovery"):
    """Load the selected permission role through a per-call client."""
    if role == "discovery":
        config.load_kube_config(
            config_file=_resolve_kubeconfig_path(),
            persist_config=False,
        )
        return None
    return kubernetes_client.new_kubernetes_api_client(role)


def _name(value: str, field_name: str, *, namespace: bool = False) -> str:
    """Backward-compatible Kubernetes resource-name validator."""
    return validate_name(value, field_name, namespace=namespace)


def get_deployment_status(namespace: str, name: str) -> dict:
    """Read a Kubernetes Deployment and its Pods without modifying them."""

    ns = _name(namespace, "namespace", namespace=True)
    nm = _name(name, "name")

    _load_kubernetes_config()

    apps_api = client.AppsV1Api()
    core_api = client.CoreV1Api()

    # Read the Deployment.
    deployment = apps_api.read_namespaced_deployment(
        name=nm,
        namespace=ns,
        _request_timeout=(5, 20),
    )

    spec = deployment.spec
    status = deployment.status
    template = getattr(spec, "template", None)
    template_metadata = getattr(template, "metadata", None)
    template_annotations = (
        getattr(template_metadata, "annotations", None) or {}
    )

    # Find Pods belonging to this Deployment.
    selector = getattr(spec, "selector", None)
    match_labels = getattr(selector, "match_labels", None) or {}

    pods = []

    if match_labels:
        label_selector = ",".join(
            f"{key}={value}"
            for key, value in match_labels.items()
        )

        pod_items = _list_all_pages(
            lambda **parameters: core_api.list_namespaced_pod(
                namespace=ns,
                label_selector=label_selector,
                **parameters,
            )
        )
    else:
        pod_items = []

    for pod in pod_items:
        pod_status = pod.status
        container_statuses = pod_status.container_statuses or []

        pods.append(
            {
                "name": pod.metadata.name,
                "phase": pod_status.phase,
                "pod_ip": pod_status.pod_ip,
                "node_name": pod.spec.node_name,
                "terminating": (
                    getattr(pod.metadata, "deletion_timestamp", None) is not None
                ),
                "ready": all(
                    container.ready for container in container_statuses
                ) if container_statuses else False,
                "containers": [
                    {
                        "name": container.name,
                        "ready": container.ready,
                        "restart_count": container.restart_count,
                        "state": (
                            next(
                                (
                                    state
                                    for state in ["running", "waiting", "terminated"]
                                    if getattr(container.state, state, None)
                                ),
                                "unknown",
                            )
                        ),
                    }
                    for container in container_statuses
                ],
            }
        )

    return {
        "namespace": ns,
        "deployment": nm,
        "desired_replicas": spec.replicas or 0,
        "replicas": getattr(status, "replicas", None) or 0,
        "ready_replicas": status.ready_replicas or 0,
        "available_replicas": status.available_replicas or 0,
        "updated_replicas": getattr(status, "updated_replicas", None) or 0,
        "generation": getattr(getattr(deployment, "metadata", None), "generation", None),
        "observed_generation": getattr(status, "observed_generation", None),
        "template_restart_timestamp": (
            template_annotations.get("cloudheal.io/restarted-at")
            if isinstance(template_annotations, dict)
            else None
        ),
        "conditions": [
            {
                "type": condition.type,
                "status": condition.status,
                "reason": condition.reason,
                "message": condition.message,
            }
            for condition in (status.conditions or [])
        ],
        "pods": pods,
    }

def restart_deployment(
    namespace: str,
    name: str,
    *,
    restart_marker: str,
) -> dict:
    """Trigger a Deployment rollout restart through the Kubernetes API."""

    ns = _name(namespace, "namespace", namespace=True)
    nm = _name(name, "name")
    if not restart_marker or len(restart_marker) > 256:
        raise ValueError("restart_marker must contain 1 to 256 characters")

    api_client = _load_kubernetes_config("recovery")
    try:
        apps_api = client.AppsV1Api(api_client=api_client)
        apps_api.patch_namespaced_deployment(
            name=nm,
            namespace=ns,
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

        return {
            "namespace": ns,
            "deployment": nm,
            "restarted_at": restart_marker,
            "accepted": True,
        }
    finally:
        if api_client is not None:
            api_client.close()


# Read-only Kubernetes discovery helpers (re-exported for backwards compatibility).
from .discovery import *  # noqa: F401,F403


def is_kubernetes_rollout_in_progress(deployment_status: dict | None) -> bool:
    """Derive whether Kubernetes is already progressing a rollout.

    A missing or unreadable status is treated conservatively as "in progress"
    by callers that need to avoid conflicting restarts. This helper itself
    returns False for missing data so policy callers can distinguish "unknown"
    from "confirmed progressing" when needed.
    """
    if not isinstance(deployment_status, dict):
        return False

    observed_generation = deployment_status.get("observed_generation")
    generation = deployment_status.get("generation")
    if (
        isinstance(observed_generation, int)
        and isinstance(generation, int)
        and observed_generation < generation
    ):
        return True

    desired = deployment_status.get("desired_replicas")
    updated = deployment_status.get("updated_replicas")
    if isinstance(desired, int) and isinstance(updated, int) and updated < desired:
        return True

    for condition in deployment_status.get("conditions") or []:
        if not isinstance(condition, dict):
            continue
        if (
            condition.get("type") == "Progressing"
            and condition.get("status") == "True"
        ):
            reason = condition.get("reason")
            if reason in {
                "NewReplicaSetCreated",
                "ReplicaSetUpdated",
            }:
                return True

    return False
