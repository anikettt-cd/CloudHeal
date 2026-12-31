"""Shared Kubernetes Deployment rollout verification."""

from typing import Any


def restart_mutation_observed(
    preflight: dict[str, Any],
    restart_marker: str | None,
    deployment: dict[str, Any],
) -> bool:
    baseline_generation = preflight.get("generation")
    generation = deployment.get("generation")
    return (
        isinstance(baseline_generation, int)
        and not isinstance(baseline_generation, bool)
        and isinstance(generation, int)
        and not isinstance(generation, bool)
        and generation > baseline_generation
        and bool(restart_marker)
        and restart_marker != preflight.get("template_restart_timestamp")
        and deployment.get("template_restart_timestamp") == restart_marker
    )


def deployment_rollout_complete(
    preflight: dict[str, Any],
    restart_marker: str | None,
    deployment: dict[str, Any],
) -> bool:
    desired = deployment.get("desired_replicas")
    replicas = deployment.get("replicas")
    updated = deployment.get("updated_replicas")
    available = deployment.get("available_replicas")
    generation = deployment.get("generation")
    observed_generation = deployment.get("observed_generation")

    if not (
        restart_mutation_observed(preflight, restart_marker, deployment)
        and isinstance(desired, int)
        and not isinstance(desired, bool)
        and desired >= 0
        and isinstance(replicas, int)
        and not isinstance(replicas, bool)
        and replicas == desired
        and isinstance(updated, int)
        and not isinstance(updated, bool)
        and updated == desired
        and isinstance(available, int)
        and not isinstance(available, bool)
        and available >= desired
        and isinstance(observed_generation, int)
        and not isinstance(observed_generation, bool)
        and observed_generation >= generation
    ):
        return False

    return any(
        condition.get("type") == "Progressing"
        and condition.get("status") == "True"
        and condition.get("reason") == "NewReplicaSetAvailable"
        for condition in deployment.get("conditions", [])
        if isinstance(condition, dict)
    )


def deployment_ready(deployment: dict[str, Any]) -> bool:
    desired = deployment.get("desired_replicas")
    ready = deployment.get("ready_replicas")
    if not isinstance(desired, int) or isinstance(desired, bool) or desired < 0:
        return False
    if not isinstance(ready, int) or isinstance(ready, bool) or ready < desired:
        return False
    if desired == 0:
        return True

    pods = deployment.get("pods")
    if not isinstance(pods, list) or any(
        not isinstance(pod, dict) for pod in pods
    ):
        return False
    active_pods = [pod for pod in pods if pod.get("terminating") is not True]
    if len(active_pods) < desired:
        return False
    return all(
        isinstance(pod, dict)
        and pod.get("ready") is True
        and pod.get("phase") == "Running"
        for pod in active_pods
    )


def deployment_pod_snapshot_incomplete(deployment: dict[str, Any]) -> bool:
    desired = deployment.get("desired_replicas")
    pods = deployment.get("pods")
    if (
        not isinstance(desired, int)
        or isinstance(desired, bool)
        or desired <= 0
        or not isinstance(pods, list)
        or any(not isinstance(pod, dict) for pod in pods)
    ):
        return False

    active_pods = [pod for pod in pods if pod.get("terminating") is not True]
    return (
        len(active_pods) < desired
        and any(pod.get("terminating") is True for pod in pods)
        and all(
            pod.get("ready") is True and pod.get("phase") == "Running"
            for pod in active_pods
        )
    )


def deployment_rollout_failed(deployment: dict[str, Any]) -> bool:
    return any(
        condition.get("type") == "Progressing"
        and condition.get("status") == "False"
        and condition.get("reason") == "ProgressDeadlineExceeded"
        for condition in deployment.get("conditions", [])
        if isinstance(condition, dict)
    )
