"""Backward-compatible import path for the Kubernetes provider adapter."""

import sys

from cloudheal_control_plane.providers.kubernetes import adapter as _adapter

sys.modules[__name__] = _adapter
