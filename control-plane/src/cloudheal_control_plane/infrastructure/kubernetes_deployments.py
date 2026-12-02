"""Backward-compatible import path for Kubernetes deployment operations."""

import sys

from cloudheal_control_plane.providers.kubernetes import deployments as _deployments

sys.modules[__name__] = _deployments
