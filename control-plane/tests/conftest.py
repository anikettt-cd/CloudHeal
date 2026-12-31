import json
import sys
from pathlib import Path

import pytest

from cloudheal_control_plane import database
from cloudheal_control_plane.security import reset_auth_failure_limiter

sys.path.insert(0, str(Path(__file__).parent))

from auth_helpers import API_ADMIN_TOKEN, API_VIEWER_TOKEN


@pytest.fixture(autouse=True)
def isolated_database(tmp_path, monkeypatch):
    monkeypatch.setattr(
        database,
        "DB_PATH",
        tmp_path / "cloudheal-test.db",
    )
    database.initialize_database()


@pytest.fixture(autouse=True)
def configure_test_authentication(monkeypatch):
    monkeypatch.setenv(
        "CLOUDHEAL_API_TOKENS",
        json.dumps(
            [
                {"token": API_VIEWER_TOKEN, "role": "read-only"},
                {"token": API_ADMIN_TOKEN, "role": "admin"},
            ]
        ),
    )
    monkeypatch.setenv("CLOUDHEAL_NODE_TOKENS", "{}")
    reset_auth_failure_limiter()