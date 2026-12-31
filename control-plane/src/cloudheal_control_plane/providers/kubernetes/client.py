"""Kubernetes client configuration for CloudHeal."""

import os
from pathlib import Path
from typing import Literal

from kubernetes import client
from kubernetes import config


DEFAULT_KUBECONFIG_PATH = Path.home() / ".kube" / "cloudheal-k3s.yaml"
KubernetesCredentialRole = Literal["discovery", "recovery", "admin"]


def resolve_kubeconfig_path(
    role: KubernetesCredentialRole = "discovery",
) -> str:
    """Resolve the credential file for a specific Kubernetes permission role."""
    env_by_role = {
        "discovery": "CLOUDHEAL_DISCOVERY_KUBECONFIG",
        "recovery": "CLOUDHEAL_RECOVERY_KUBECONFIG",
        "admin": "CLOUDHEAL_ADMIN_KUBECONFIG",
    }
    if role not in env_by_role:
        raise ValueError("Unsupported Kubernetes credential role")

    raw = os.environ.get(env_by_role[role], "").strip()
    if role == "discovery" and not raw:
        raw = os.environ.get("KUBECONFIG", "").strip()

    if raw:
        path = raw
    elif role == "discovery":
        path = str(DEFAULT_KUBECONFIG_PATH)
    else:
        raise config.ConfigException(
            f"{env_by_role[role]} must be configured"
        )

    if role != "discovery":
        discovery_path = resolve_kubeconfig_path("discovery")
        discovery_paths = discovery_path.split(os.pathsep)
        normalized_discovery_paths = {
            str(Path(item).expanduser().resolve())
            for item in discovery_paths
            if item
        }
        if str(Path(path).expanduser().resolve()) in normalized_discovery_paths:
            raise config.ConfigException(
                f"{env_by_role[role]} must use a separate Kubernetes identity"
            )
    return path


def load_kubernetes_config() -> None:
    """Load the discovery identity for legacy global-client callers."""
    config.load_kube_config(
        config_file=resolve_kubeconfig_path("discovery"),
        persist_config=False,
    )


def new_kubernetes_api_client(
    role: KubernetesCredentialRole,
) -> client.ApiClient:
    """Create an isolated API client for a non-discovery permission role."""
    if role == "discovery":
        raise ValueError(
            "Discovery uses the read-only global client for compatibility"
        )
    return config.new_client_from_config(
        config_file=resolve_kubeconfig_path(role),
        persist_config=False,
    )
