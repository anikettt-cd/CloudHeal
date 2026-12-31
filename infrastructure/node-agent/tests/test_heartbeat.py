import asyncio
from unittest.mock import patch

from cloudheal_node_agent import heartbeat


def test_send_heartbeat_payload_contains_host_telemetry(monkeypatch):
    monkeypatch.setenv(
        "CLOUDHEAL_NODE_TOKEN",
        "test-node-token-0123456789-abcdefgh",
    )
    monkeypatch.setenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", "true")
    monkeypatch.setattr(heartbeat, "get_node_id", lambda: "node-123")
    monkeypatch.setattr(
        heartbeat,
        "get_system_info",
        lambda: {"hostname": "test-host", "cpu": {"usage_percent": 12.5}},
    )

    with patch("cloudheal_node_agent.heartbeat.httpx.post") as mock_post:
        mock_post.return_value.raise_for_status = lambda: None
        asyncio.run(heartbeat.send_heartbeat("http://example:9000"))

    payload = mock_post.call_args.kwargs["json"]
    assert mock_post.call_args.kwargs["headers"] == {
        "Authorization": "Bearer test-node-token-0123456789-abcdefgh"
    }
    assert payload["system_info"]["hostname"] == "test-host"
    assert payload["runtime_info"] == {}


def test_heartbeat_loop_survives_http_failure(monkeypatch):
    calls = {"count": 0}

    async def fake_send(url):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("temporary failure")
        raise asyncio.CancelledError

    async def fake_sleep(_):
        return None

    monkeypatch.setattr(heartbeat, "send_heartbeat", fake_send)
    monkeypatch.setattr(heartbeat.asyncio, "sleep", fake_sleep)

    try:
        asyncio.run(heartbeat.heartbeat_loop("http://example:9000"))
    except asyncio.CancelledError:
        pass

    assert calls["count"] == 2
