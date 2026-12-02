from unittest.mock import patch

import httpx
import pytest

from cloudheal_node_agent import registration


def test_register_with_control_plane_success(monkeypatch):
    monkeypatch.setattr(registration, "get_node_id", lambda: "node-123")
    monkeypatch.setattr(registration, "get_hostname", lambda: "test-host")
    monkeypatch.setattr(registration, "get_local_ip", lambda: "100.1.2.3")
    monkeypatch.setattr(registration, "get_system_info", lambda: {"hostname": "test-host"})
    monkeypatch.setattr(registration, "get_runtime_info", lambda: {"available": False})

    with patch("cloudheal_node_agent.registration.httpx.post") as mock_post:
        mock_post.return_value.raise_for_status = lambda: None
        registration.register_with_control_plane("http://example:9000")

    mock_post.assert_called_once()
    assert mock_post.call_args.args[0] == "http://example:9000/nodes/register"


def test_register_with_control_plane_raises_on_http_error(monkeypatch):
    monkeypatch.setattr(registration, "get_node_id", lambda: "node-123")
    monkeypatch.setattr(registration, "get_hostname", lambda: "test-host")
    monkeypatch.setattr(registration, "get_local_ip", lambda: "100.1.2.3")
    monkeypatch.setattr(registration, "get_system_info", lambda: {"hostname": "test-host"})
    monkeypatch.setattr(registration, "get_runtime_info", lambda: {"available": False})

    with patch("cloudheal_node_agent.registration.httpx.post") as mock_post:
        mock_post.return_value.raise_for_status.side_effect = httpx.HTTPStatusError(
            "boom",
            request=httpx.Request("POST", "http://example:9000/nodes/register"),
            response=httpx.Response(500),
        )
        with pytest.raises(httpx.HTTPStatusError):
            registration.register_with_control_plane("http://example:9000")
