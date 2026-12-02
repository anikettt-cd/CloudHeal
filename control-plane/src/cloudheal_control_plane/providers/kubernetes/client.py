"""Kubernetes client configuration for CloudHeal."""

import os
from pathlib import Path

from kubernetes import config


DEFAULT_KUBECONFIG_PATH = Path.home() / ".kube" / "cloudheal-k3s.yaml"


def resolve_kubeconfig_path() -> str:
    """Resolve the kubeconfig path, honoring Kubernetes' KUBECONFIG setting."""
    raw = os.environ.get("KUBECONFIG", "").strip()

    if raw:
        return raw

    return str(DEFAULT_KUBECONFIG_PATH)


def load_kubernetes_config() -> None:
    """Load Kubernetes configuration without persisting context changes."""
    config.load_kube_config(
        config_file=resolve_kubeconfig_path(),
        persist_config=False,
    )
