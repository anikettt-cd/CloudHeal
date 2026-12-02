"""Backward-compatible import path for Kubernetes discovery."""

import sys

from cloudheal_control_plane.providers.kubernetes import discovery as _discovery

sys.modules[__name__] = _discovery
