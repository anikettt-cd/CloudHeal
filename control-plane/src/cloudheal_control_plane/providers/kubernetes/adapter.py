
from kubernetes import client, config
from kubernetes.client.rest import ApiException

from . import client as kubernetes_client
from .discovery import (
    KubernetesDiscoveryError,
    _attr,
    _call,
    _list_all_pages,
    _normalize_timestamp,
    list_events,
)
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


ADVISORY_MAX_EVENTS = 3


def _selector_matches(labels: dict, selector) -> bool:
    if not isinstance(labels, dict):
        raise ValueError("Kubernetes object labels are invalid")
    match_labels = _attr(selector, "match_labels", {}) or {}
    if any(labels.get(key) != value for key, value in match_labels.items()):
        return False

    for requirement in _attr(selector, "match_expressions", []) or []:
        key = _attr(requirement, "key")
        operator = _attr(requirement, "operator")
        values = _attr(requirement, "values", []) or []
        present = key in labels
        if operator == "In" and (not present or labels[key] not in values):
            return False
        if operator == "NotIn" and present and labels[key] in values:
            return False
        if operator == "Exists" and not present:
            return False
        if operator == "DoesNotExist" and present:
            return False
        if operator not in {"In", "NotIn", "Exists", "DoesNotExist"}:
            raise ValueError("Deployment selector contains an unsupported operator")
    return True


def _validate_selector(selector) -> None:
    match_labels = _attr(selector, "match_labels", {}) or {}
    if not isinstance(match_labels, dict):
        raise ValueError("Deployment selector matchLabels is invalid")
    expressions = _attr(selector, "match_expressions", []) or []
    if not match_labels and not expressions:
        raise ValueError("Deployment selector is empty")
    for requirement in expressions:
        operator = _attr(requirement, "operator")
        values = _attr(requirement, "values", []) or []
        if (
            not _attr(requirement, "key")
            or operator not in {"In", "NotIn", "Exists", "DoesNotExist"}
            or (operator in {"In", "NotIn"} and not values)
            or (
                operator in {"Exists", "DoesNotExist"}
                and values
            )
        ):
            raise ValueError("Deployment selector expression is invalid")


def _controller_owner(references, kind: str, uid: str) -> bool:
    return any(
        _attr(reference, "kind") == kind
        and _attr(reference, "uid") == uid
        and _attr(reference, "controller", False) is True
        for reference in references or []
    )


def _event_could_match_target(
    involved: dict,
    event_namespace: str | None,
    target_identities: set[tuple[str, str, str]],
    namespace: str,
) -> bool:
    if event_namespace is not None and event_namespace != namespace:
        return False

    involved_namespace = involved.get("namespace")
    if involved_namespace is not None and involved_namespace != namespace:
        return False

    kind = involved.get("kind")
    name = involved.get("name")
    return any(
        target_namespace == namespace
        and (kind is None or kind == target_kind)
        and (name is None or name == target_name)
        for target_kind, target_name, target_namespace in target_identities
    )


def get_deployment_advisory_evidence(namespace: str, name: str) -> dict:
    """Collect a bounded, read-only snapshot with UID-verified workload scope."""
    ns = _name(namespace, "namespace", namespace=True)
    nm = _name(name, "name")
    _load_kubernetes_config("discovery")

    apps_api = client.AppsV1Api()
    core_api = client.CoreV1Api()
    deployment = _call(
        apps_api.read_namespaced_deployment,
        name=nm,
        namespace=ns,
        _request_timeout=(5, 20),
    )
    metadata = _attr(deployment, "metadata")
    spec = _attr(deployment, "spec")
    status = _attr(deployment, "status")
    deployment_uid = _attr(metadata, "uid")
    deployment_resource_version = _attr(metadata, "resource_version")
    selector = _attr(spec, "selector")
    errors: dict[str, str] = {}
    partial = False
    selector_valid = selector is not None
    if selector_valid:
        try:
            _validate_selector(selector)
        except ValueError:
            selector_valid = False
    if not selector_valid:
        partial = True
        errors["selector"] = "Deployment selector is unavailable or invalid"

    deployment_data = {
        "name": _attr(metadata, "name"),
        "namespace": _attr(metadata, "namespace"),
        "uid": deployment_uid,
        "generation": _attr(metadata, "generation"),
        "observed_generation": _attr(status, "observed_generation"),
        "desired_replicas": _attr(spec, "replicas"),
        "replicas": _attr(status, "replicas"),
        "ready_replicas": _attr(status, "ready_replicas"),
        "available_replicas": _attr(status, "available_replicas"),
        "updated_replicas": _attr(status, "updated_replicas"),
        "conditions": [
            {
                "type": _attr(condition, "type"),
                "status": _attr(condition, "status"),
                "reason": _attr(condition, "reason"),
                "message": _attr(condition, "message"),
            }
            for condition in (_attr(status, "conditions", []) or [])
        ],
    }
    if (
        not deployment_uid
        or not deployment_resource_version
        or not all(
            deployment_data[field] is not None
            for field in (
                "generation",
                "observed_generation",
                "desired_replicas",
                "replicas",
                "ready_replicas",
                "available_replicas",
                "updated_replicas",
            )
        )
    ):
        partial = True
        errors["deployment"] = "Deployment identity or rollout status is incomplete"

    owned_replica_sets: dict[str, str] = {}
    replica_set_uids: set[str] = set()
    replica_sets_complete = False
    try:
        replica_sets = _list_all_pages(
            lambda **parameters: apps_api.list_namespaced_replica_set(
                namespace=ns,
                **parameters,
            )
        )
        replica_sets_complete = True
        if deployment_uid and selector_valid:
            for replica_set in replica_sets:
                rs_metadata = _attr(replica_set, "metadata")
                labels = _attr(rs_metadata, "labels", {}) or {}
                if not _selector_matches(labels, selector):
                    continue
                rs_uid = _attr(rs_metadata, "uid")
                owners = _attr(rs_metadata, "owner_references", []) or []
                if not rs_uid:
                    partial = True
                    errors["replicasets"] = "A selector-matching ReplicaSet has no UID"
                    continue
                replica_set_uids.add(rs_uid)
                if _controller_owner(owners, "Deployment", deployment_uid):
                    owned_replica_sets[rs_uid] = _attr(rs_metadata, "name") or ""
                elif not any(
                    _attr(owner, "controller", False) is True
                    for owner in owners
                ):
                    partial = True
                    errors["replicasets"] = "A selector-matching ReplicaSet has ambiguous ownership"
        else:
            partial = True
            errors["replicasets"] = "Deployment ownership identity is unavailable"
    except KubernetesDiscoveryError:
        partial = True
        errors["replicasets"] = "ReplicaSet ownership could not be collected"

    pods_data: list[dict] = []
    try:
        pods = _list_all_pages(
            lambda **parameters: core_api.list_namespaced_pod(
                namespace=ns,
                **parameters,
            )
        )
        for pod in pods:
            pod_metadata = _attr(pod, "metadata")
            labels = _attr(pod_metadata, "labels", {}) or {}
            try:
                selector_match = selector_valid and _selector_matches(
                    labels,
                    selector,
                )
            except ValueError:
                selector_match = False
                partial = True
                errors["pods"] = "Deployment selector could not be evaluated"
            if not selector_match:
                continue

            owners = _attr(pod_metadata, "owner_references", []) or []
            owner_uids = {
                _attr(owner, "uid")
                for owner in owners
                if _attr(owner, "kind") == "ReplicaSet"
                and _attr(owner, "controller", False) is True
            }
            owned_uid = next(
                (uid for uid in owner_uids if uid in owned_replica_sets),
                None,
            )
            if owned_uid is None:
                if (
                    not replica_sets_complete
                    or not owner_uids
                    or any(not uid for uid in owner_uids)
                    or any(uid not in replica_set_uids for uid in owner_uids)
                ):
                    partial = True
                    errors["pods"] = "A selector-matching Pod has unverified ownership"
                continue

            pod_status = _attr(pod, "status")
            container_statuses = _attr(
                pod_status,
                "container_statuses",
                [],
            ) or []
            pod_uid = _attr(pod_metadata, "uid")
            if not pod_uid or pod_status is None:
                partial = True
                errors["pods"] = "An owned Pod has incomplete identity or status"
            pods_data.append(
                {
                    "name": _attr(pod_metadata, "name"),
                    "namespace": _attr(pod_metadata, "namespace"),
                    "uid": pod_uid,
                    "replicaset_uid": owned_uid,
                    "deletion_timestamp": _normalize_timestamp(
                        _attr(pod_metadata, "deletion_timestamp")
                    ),
                    "phase": _attr(pod_status, "phase"),
                    "ready": (
                        all(
                            _attr(container, "ready", False)
                            for container in container_statuses
                        )
                        if container_statuses
                        else False
                    ),
                    "restart_count": sum(
                        _attr(container, "restart_count", 0) or 0
                        for container in container_statuses
                    ),
                    "containers": [
                        {
                            "name": _attr(container, "name"),
                            "ready": _attr(container, "ready"),
                            "restart_count": _attr(container, "restart_count"),
                        }
                        for container in container_statuses
                    ],
                }
            )
    except KubernetesDiscoveryError:
        partial = True
        errors["pods"] = "Pod ownership could not be collected"

    targets: dict[str, tuple[str, str, str]] = {}
    if deployment_uid:
        targets[deployment_uid] = ("Deployment", nm, ns)
    for rs_uid, rs_name in owned_replica_sets.items():
        targets[rs_uid] = ("ReplicaSet", rs_name, ns)
    for pod in pods_data:
        if pod["uid"]:
            targets[pod["uid"]] = ("Pod", pod["name"], ns)

    candidate_events: list[dict] = []
    ambiguous_events = 0
    try:
        namespace_events = list_events(namespace=ns)
        target_identities = set(targets.values())
        for source_index, event in enumerate(namespace_events):
            involved = event.get("involved_object") or {}
            event_uid = involved.get("uid")
            if not event_uid:
                if _event_could_match_target(
                    involved,
                    event.get("namespace"),
                    target_identities,
                    ns,
                ):
                    ambiguous_events += 1
                continue

            expected = targets.get(event_uid)
            if expected is not None:
                if (
                    involved.get("kind"),
                    involved.get("name"),
                    involved.get("namespace"),
                ) != expected:
                    ambiguous_events += 1
                    continue
            else:
                continue

            candidate_events.append(
                {
                    "type": event.get("type"),
                    "reason": event.get("reason"),
                    "message": event.get("message"),
                    "count": event.get("count"),
                    "timestamp": _normalize_timestamp(event.get("timestamp")),
                    "involved_object": involved,
                    "source_index": source_index,
                    "partial": bool(event.get("partial")),
                }
            )
            if event.get("partial"):
                partial = True
                errors["events"] = "A workload event is incomplete"
    except KubernetesDiscoveryError:
        partial = True
        errors["events"] = "Workload events could not be collected"

    if ambiguous_events:
        partial = True
        errors["event_identity"] = "Some potentially relevant events lack matching object identity"
    omitted_events = max(0, len(candidate_events) - ADVISORY_MAX_EVENTS)
    if omitted_events:
        partial = True
        errors["event_limit"] = "Relevant workload events exceeded the advisory selection limit"

    deployment_unchanged = False
    try:
        final_deployment = _call(
            apps_api.read_namespaced_deployment,
            name=nm,
            namespace=ns,
            _request_timeout=(5, 20),
        )
        final_metadata = _attr(final_deployment, "metadata")
        deployment_unchanged = (
            bool(deployment_resource_version)
            and _attr(final_metadata, "uid") == deployment_uid
            and _attr(final_metadata, "generation")
            == _attr(metadata, "generation")
            and _attr(final_metadata, "resource_version")
            == deployment_resource_version
        )
        if not deployment_unchanged:
            partial = True
            errors["snapshot"] = "Deployment changed during advisory evidence collection"
    except KubernetesDiscoveryError:
        partial = True
        errors["snapshot"] = "Deployment could not be revalidated after collection"

    return {
        "deployment": deployment_data,
        "pods": pods_data,
        "events": candidate_events[:ADVISORY_MAX_EVENTS],
        "deployment_unchanged_during_collection": deployment_unchanged,
        "partial": partial,
        "errors": errors,
        "event_selection": {
            "candidate_count": len(candidate_events),
            "included_count": min(
                len(candidate_events),
                ADVISORY_MAX_EVENTS,
            ),
            "omitted_relevant_count": omitted_events,
            "ambiguous_count": ambiguous_events,
        },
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
