import json
import subprocess
from unittest.mock import MagicMock, patch

from cloudheal_node_agent.runtime_info import get_runtime_info


def test_docker_cli_missing():
    with patch("cloudheal_node_agent.runtime_info.shutil.which", return_value=None):
        result = get_runtime_info()

    assert result["available"] is False
    assert result["error"] == "Docker CLI was not found"


def test_docker_info_timeout():
    with (
        patch("cloudheal_node_agent.runtime_info.shutil.which", return_value="/usr/bin/docker"),
        patch(
            "cloudheal_node_agent.runtime_info.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="docker info", timeout=15),
        ),
    ):
        result = get_runtime_info()

    assert result["available"] is False
    assert result["error"] == "Docker runtime discovery timed out"


def test_docker_cli_execution_error():
    with (
        patch("cloudheal_node_agent.runtime_info.shutil.which", return_value="/usr/bin/docker"),
        patch(
            "cloudheal_node_agent.runtime_info.subprocess.run",
            side_effect=OSError("permission denied"),
        ),
    ):
        result = get_runtime_info()

    assert result["available"] is False
    assert "Could not execute Docker CLI" in result["error"]


def test_docker_info_nonzero_exit():
    with (
        patch("cloudheal_node_agent.runtime_info.shutil.which", return_value="/usr/bin/docker"),
        patch(
            "cloudheal_node_agent.runtime_info.subprocess.run",
            return_value=MagicMock(returncode=1, stdout="", stderr="Docker is unavailable"),
        ),
    ):
        result = get_runtime_info()

    assert result["available"] is False
    assert result["error"] == "Docker is unavailable"


def test_docker_info_invalid_json():
    with (
        patch("cloudheal_node_agent.runtime_info.shutil.which", return_value="/usr/bin/docker"),
        patch(
            "cloudheal_node_agent.runtime_info.subprocess.run",
            return_value=MagicMock(returncode=0, stdout="not-json", stderr=""),
        ),
    ):
        result = get_runtime_info()

    assert result["available"] is False
    assert result["error"] == "Docker returned invalid JSON"


def test_successful_discovery():
    info = {
        "OperatingSystem": "Docker Desktop",
        "Architecture": "aarch64",
        "NCPU": 8,
        "MemTotal": 4096,
    }

    with (
        patch("cloudheal_node_agent.runtime_info.shutil.which", return_value="/usr/bin/docker"),
        patch(
            "cloudheal_node_agent.runtime_info.subprocess.run",
            side_effect=[
                MagicMock(returncode=0, stdout=json.dumps(info), stderr=""),
                MagicMock(returncode=0, stdout="29.8.2\n", stderr=""),
            ],
        ),
    ):
        result = get_runtime_info()

    assert result == {
        "available": True,
        "runtime": "docker",
        "version": "29.8.2",
        "operating_system": "Docker Desktop",
        "architecture": "aarch64",
        "cpu_count": 8,
        "memory_bytes": 4096,
        "error": None,
    }


def test_version_command_failure_does_not_mark_runtime_unavailable():
    info = {
        "OperatingSystem": "Docker Desktop",
        "Architecture": "aarch64",
        "NCPU": 8,
        "MemTotal": 4096,
    }

    with (
        patch("cloudheal_node_agent.runtime_info.shutil.which", return_value="/usr/bin/docker"),
        patch(
            "cloudheal_node_agent.runtime_info.subprocess.run",
            side_effect=[
                MagicMock(returncode=0, stdout=json.dumps(info), stderr=""),
                subprocess.TimeoutExpired(cmd="docker version", timeout=10),
            ],
        ),
    ):
        result = get_runtime_info()

    assert result["available"] is True
    assert result["version"] is None
    assert result["operating_system"] == "Docker Desktop"
    assert result["error"] is None
