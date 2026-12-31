import asyncio
import socket
import threading
import time
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

from cloudheal_node_agent import api
from fastapi.testclient import TestClient
import httpx
import uvicorn


_NODE_TOKEN = "test-node-token-0123456789-abcdefgh"


@contextmanager
def _running_uvicorn(asgi_app):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    sock.setblocking(False)
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            asgi_app,
            host="127.0.0.1",
            port=port,
            lifespan="off",
            log_level="critical",
            proxy_headers=False,
        )
    )
    thread = threading.Thread(
        target=lambda: asyncio.run(server.serve(sockets=[sock])),
        daemon=True,
    )
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    if not server.started:
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()
        raise RuntimeError("Uvicorn test server did not start")
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()


def test_register_until_success_retries(monkeypatch):
    monkeypatch.setattr(api, "_registered_with_control_plane", False)
    calls = {"count": 0}

    def fake_register(url):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("temporary failure")

    monkeypatch.setattr(api, "register_with_control_plane", fake_register)

    async def fake_sleep(_):
        return None

    monkeypatch.setattr(api.asyncio, "sleep", fake_sleep)

    asyncio.run(api._register_until_success("http://example:9000"))

    assert calls["count"] == 2
    assert api._registered_with_control_plane is True


def test_registration_cancellation_drains_in_flight_request(monkeypatch):
    started = threading.Event()
    allow_completion = threading.Event()
    monkeypatch.setattr(api, "_registered_with_control_plane", False)

    def blocking_register(_url):
        started.set()
        allow_completion.wait(timeout=2)

    monkeypatch.setattr(api, "register_with_control_plane", blocking_register)

    async def exercise_cancellation():
        task = asyncio.create_task(
            api._register_until_success("http://example:9000")
        )
        assert await asyncio.to_thread(started.wait, 1)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        allow_completion.set()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("Cancellation was not propagated")

    asyncio.run(exercise_cancellation())


def test_register_then_heartbeat_waits_for_registration(monkeypatch):
    events = []

    async def fake_register(url):
        events.append("register-start")
        await asyncio.sleep(0)
        events.append("register-success")

    async def fake_heartbeat(url):
        events.append("heartbeat-start")

    monkeypatch.setattr(api, "_register_until_success", fake_register)
    monkeypatch.setattr(api, "heartbeat_loop", fake_heartbeat)

    asyncio.run(api._register_then_start_heartbeat("http://example:9000"))

    assert events == [
        "register-start",
        "register-success",
        "heartbeat-start",
    ]


def test_lifespan_cancels_registration_and_heartbeat_task(monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def fake_lifecycle(url):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    monkeypatch.setattr(api, "_register_then_start_heartbeat", fake_lifecycle)

    async def exercise():
        async with api.lifespan(api.app):
            await asyncio.sleep(0)
            assert started.is_set()

    asyncio.run(exercise())

    assert cancelled.is_set()


def test_node_information_routes_require_agent_token(monkeypatch):
    monkeypatch.setenv("CLOUDHEAL_NODE_TOKEN", _NODE_TOKEN)
    with TestClient(api.app) as client:
        assert client.get("/identity").status_code == 401
        assert client.get("/system").status_code == 401
        assert client.get("/health").status_code == 200


def test_readiness_waits_for_control_plane_registration(monkeypatch):
    monkeypatch.setattr(api, "_registered_with_control_plane", False)
    with TestClient(api.app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 503

    with (
        patch.object(api, "_registered_with_control_plane", True),
        patch.object(api, "has_recent_heartbeat", return_value=True),
        patch.object(api, "_register_then_start_heartbeat", new=AsyncMock()),
        TestClient(api.app) as client,
    ):
        assert client.get("/ready").json() == {"status": "ready"}


def test_readiness_fails_when_control_plane_heartbeat_is_stale(monkeypatch):
    with (
        patch.object(api, "_registered_with_control_plane", True),
        patch.object(api, "has_recent_heartbeat", return_value=False),
        patch.object(api, "_register_then_start_heartbeat", new=AsyncMock()),
        TestClient(api.app) as client,
    ):
        response = client.get("/ready")

    assert response.status_code == 503


def test_node_information_routes_accept_valid_agent_token(monkeypatch):
    monkeypatch.setenv("CLOUDHEAL_NODE_TOKEN", _NODE_TOKEN)
    with (
        patch("cloudheal_node_agent.api.get_node_id", return_value="node-123"),
        patch(
            "cloudheal_node_agent.api.get_system_info",
            return_value={"cpu": {"usage_percent": 1.0}},
        ),
        TestClient(
            api.app,
            headers={"Authorization": f"Bearer {_NODE_TOKEN}"},
        ) as client,
    ):
        assert client.get("/identity").json() == {"node_id": "node-123"}
        assert client.get("/system").json() == {
            "cpu": {"usage_percent": 1.0}
        }


def test_node_information_routes_fail_closed_without_token(monkeypatch):
    monkeypatch.delenv("CLOUDHEAL_NODE_TOKEN", raising=False)
    with TestClient(api.app) as client:
        response = client.get(
            "/system",
            headers={"Authorization": f"Bearer {_NODE_TOKEN}"},
        )
    assert response.status_code == 503


def test_authenticated_node_route_rejects_remote_http(monkeypatch):
    monkeypatch.setenv("CLOUDHEAL_NODE_TOKEN", _NODE_TOKEN)
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.delenv("CLOUDHEAL_TRUSTED_PROXY_IPS", raising=False)
    with TestClient(
        api.app,
        base_url="http://node-agent.example",
        headers={"Authorization": f"Bearer {_NODE_TOKEN}"},
        client=("203.0.113.30", 12345),
    ) as client:
        response = client.get("/system")
    assert response.status_code == 426


def test_remote_http_cannot_use_localhost_host_header(monkeypatch):
    monkeypatch.setenv("CLOUDHEAL_NODE_TOKEN", _NODE_TOKEN)
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.delenv("CLOUDHEAL_TRUSTED_PROXY_IPS", raising=False)
    with TestClient(
        api.app,
        base_url="http://node-agent.example",
        headers={
            "Authorization": f"Bearer {_NODE_TOKEN}",
            "Host": "localhost",
        },
        client=("203.0.113.31", 12345),
    ) as client:
        response = client.get("/system")
    assert response.status_code == 426


def test_untrusted_forwarded_https_is_rejected(monkeypatch):
    monkeypatch.setenv("CLOUDHEAL_NODE_TOKEN", _NODE_TOKEN)
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.delenv("CLOUDHEAL_TRUSTED_PROXY_IPS", raising=False)
    with TestClient(
        api.app,
        base_url="https://node-agent.example",
        headers={
            "Authorization": f"Bearer {_NODE_TOKEN}",
            "X-Forwarded-Proto": "https",
        },
        client=("203.0.113.32", 12345),
    ) as client:
        response = client.get("/system")
    assert response.status_code == 426


def test_untrusted_forwarded_header_syntax_is_rejected(monkeypatch):
    monkeypatch.setenv("CLOUDHEAL_NODE_TOKEN", _NODE_TOKEN)
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.delenv("CLOUDHEAL_TRUSTED_PROXY_IPS", raising=False)
    with TestClient(
        api.app,
        base_url="https://node-agent.example",
        headers={
            "Authorization": f"Bearer {_NODE_TOKEN}",
            "Forwarded": "for=203.0.113.33;proto=https",
        },
        client=("203.0.113.33", 12345),
    ) as client:
        response = client.get("/system")
    assert response.status_code == 426


def test_trusted_proxy_https_direct_https_and_loopback_http_are_allowed(
    monkeypatch,
):
    monkeypatch.setenv("CLOUDHEAL_NODE_TOKEN", _NODE_TOKEN)
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.setenv("CLOUDHEAL_TRUSTED_PROXY_IPS", "203.0.113.0/24")
    with (
        TestClient(
            api.app,
            base_url="http://node-agent.example",
            headers={
                "Authorization": f"Bearer {_NODE_TOKEN}",
                "X-Forwarded-Proto": "https",
            },
            client=("203.0.113.40", 12345),
        ) as proxy_client,
        TestClient(
            api.app,
            base_url="https://node-agent.example",
            headers={"Authorization": f"Bearer {_NODE_TOKEN}"},
            client=("203.0.113.41", 12345),
        ) as https_client,
        TestClient(
            api.app,
            base_url="http://node-agent.example",
            headers={"Authorization": f"Bearer {_NODE_TOKEN}"},
            client=("127.0.0.1", 12345),
        ) as loopback_client,
    ):
        assert proxy_client.get("/system").status_code == 200
        assert https_client.get("/system").status_code == 200
        assert loopback_client.get("/system").status_code == 200


def test_trusted_proxy_ignores_forwarded_for_for_peer_validation(monkeypatch):
    monkeypatch.setenv("CLOUDHEAL_NODE_TOKEN", _NODE_TOKEN)
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.setenv("CLOUDHEAL_TRUSTED_PROXY_IPS", "203.0.113.0/24")
    with TestClient(
        api.app,
        base_url="http://node-agent.example",
        headers={
            "Authorization": f"Bearer {_NODE_TOKEN}",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-For": "127.0.0.1",
        },
        client=("203.0.113.42", 12345),
    ) as client:
        response = client.get("/system")
    assert response.status_code == 200


def test_forwarded_for_cannot_impersonate_a_trusted_proxy(monkeypatch):
    monkeypatch.setenv("CLOUDHEAL_NODE_TOKEN", _NODE_TOKEN)
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.setenv("CLOUDHEAL_TRUSTED_PROXY_IPS", "198.51.100.0/24")
    with TestClient(
        api.app,
        base_url="http://node-agent.example",
        headers={
            "Authorization": f"Bearer {_NODE_TOKEN}",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-For": "198.51.100.25",
        },
        client=("203.0.113.42", 12345),
    ) as client:
        response = client.get("/system")
    assert response.status_code == 426


def test_supported_startup_disables_uvicorn_proxy_header_rewriting(
    monkeypatch,
):
    from cloudheal_node_agent.main import main

    monkeypatch.delenv("CLOUDHEAL_NODE_AGENT_HOST", raising=False)
    monkeypatch.delenv("CLOUDHEAL_NODE_AGENT_TLS_CERTFILE", raising=False)
    monkeypatch.delenv("CLOUDHEAL_NODE_AGENT_TLS_KEYFILE", raising=False)
    with patch("cloudheal_node_agent.main.uvicorn.run") as run:
        main()
    assert run.call_args.kwargs["proxy_headers"] is False


def test_real_uvicorn_preserves_peer_for_trusted_proxy_validation(monkeypatch):
    monkeypatch.setenv("CLOUDHEAL_NODE_TOKEN", _NODE_TOKEN)
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.setenv("CLOUDHEAL_TRUSTED_PROXY_IPS", "203.0.113.99")
    with (
        patch(
            "cloudheal_node_agent.api.get_system_info",
            return_value={"cpu": {"usage_percent": 1.0}},
        ),
        _running_uvicorn(api.app) as url,
        httpx.Client(trust_env=False) as client,
    ):
        response = client.get(
            f"{url}/system",
            headers={
                "Authorization": f"Bearer {_NODE_TOKEN}",
                "Host": "localhost",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-For": "203.0.113.99",
            },
        )
    assert response.status_code == 426

    monkeypatch.setenv("CLOUDHEAL_TRUSTED_PROXY_IPS", "127.0.0.1")
    with (
        patch(
            "cloudheal_node_agent.api.get_system_info",
            return_value={"cpu": {"usage_percent": 1.0}},
        ),
        _running_uvicorn(api.app) as url,
        httpx.Client(trust_env=False) as client,
    ):
        response = client.get(
            f"{url}/system",
            headers={
                "Authorization": f"Bearer {_NODE_TOKEN}",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-For": "203.0.113.99",
            },
        )
    assert response.status_code == 200
