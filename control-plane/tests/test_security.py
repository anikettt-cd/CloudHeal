import asyncio
import json
import socket
import sqlite3
import threading
import time
from contextlib import contextmanager
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
import uvicorn

from cloudheal_control_plane.api import app
from cloudheal_control_plane.security import reset_auth_failure_limiter
from auth_helpers import API_ADMIN_TOKEN, API_VIEWER_TOKEN


@contextmanager
def _running_uvicorn(asgi_app, *, proxy_headers: bool, forwarded_allow_ips=None):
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
            proxy_headers=proxy_headers,
            forwarded_allow_ips=forwarded_allow_ips,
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


def _node_token_map(monkeypatch, node_id: str, token: str) -> None:
    monkeypatch.setenv(
        "CLOUDHEAL_NODE_TOKENS",
        json.dumps({node_id: token}),
    )


def test_health_is_public_but_protected_routes_require_authentication():
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/ready").json() == {"status": "ready"}
        response = client.get("/nodes")
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_readiness_fails_when_database_is_unavailable():
    with TestClient(app) as client:
        with patch(
            "cloudheal_control_plane.api.get_connection",
            side_effect=sqlite3.OperationalError("sensitive path details"),
        ):
            response = client.get("/ready")

    assert response.status_code == 503
    assert "sensitive path details" not in response.text


def test_read_only_user_can_read_but_cannot_mutate():
    with (
        patch("cloudheal_control_plane.api.scale_k8s_deployment") as scale,
        TestClient(
            app,
            headers={"Authorization": f"Bearer {API_VIEWER_TOKEN}"},
        ) as client,
    ):
        assert client.get("/nodes").status_code == 200
        response = client.post(
            "/infrastructure/kubernetes/namespaces/default/"
            "deployments/api/scale",
            json={"replicas": 2},
        )

    assert response.status_code == 403
    scale.assert_not_called()


def test_admin_user_can_call_mutation_route():
    expected = {"accepted": True, "replicas": 2}
    with (
        patch(
            "cloudheal_control_plane.api.scale_k8s_deployment",
            return_value=expected,
        ),
        TestClient(
            app,
            headers={"Authorization": f"Bearer {API_ADMIN_TOKEN}"},
        ) as client,
    ):
        response = client.post(
            "/infrastructure/kubernetes/namespaces/default/"
            "deployments/api/scale",
            json={"replicas": 2},
        )

    assert response.status_code == 200
    assert response.json() == expected


def test_authentication_fails_closed_without_configured_tokens(monkeypatch):
    monkeypatch.delenv("CLOUDHEAL_API_TOKENS", raising=False)
    with TestClient(
        app,
        headers={"Authorization": f"Bearer {API_ADMIN_TOKEN}"},
    ) as client:
        response = client.get("/nodes")
    assert response.status_code == 503


def test_metrics_are_admin_only_and_exclude_request_paths():
    with TestClient(app) as client:
        assert client.get("/metrics").status_code == 401
        client.get("/health")
    with TestClient(
        app,
        headers={"Authorization": f"Bearer {API_ADMIN_TOKEN}"},
    ) as client:
        response = client.get("/metrics")

    assert response.status_code == 200
    assert 'method="GET"' in response.text
    assert "cloudheal_http_request_duration_seconds_bucket" in response.text
    assert "/health" not in response.text
    assert API_ADMIN_TOKEN not in response.text


def test_authentication_rate_limits_repeated_invalid_tokens():
    reset_auth_failure_limiter()
    with TestClient(
        app,
        headers={"Authorization": "Bearer invalid-token"},
    ) as client:
        for _ in range(20):
            assert client.get("/nodes").status_code == 401
        response = client.get("/nodes")
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) > 0


def test_authenticated_non_loopback_http_is_rejected(monkeypatch):
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.delenv("CLOUDHEAL_TRUSTED_PROXY_IPS", raising=False)
    with TestClient(
        app,
        base_url="http://control-plane.example",
        headers={"Authorization": f"Bearer {API_ADMIN_TOKEN}"},
        client=("203.0.113.10", 12345),
    ) as client:
        response = client.get("/nodes")
    assert response.status_code == 426


def test_remote_http_cannot_use_localhost_host_header(monkeypatch):
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.delenv("CLOUDHEAL_TRUSTED_PROXY_IPS", raising=False)
    with TestClient(
        app,
        base_url="http://control-plane.example",
        headers={
            "Authorization": f"Bearer {API_ADMIN_TOKEN}",
            "Host": "localhost",
        },
        client=("203.0.113.11", 12345),
    ) as client:
        response = client.get("/nodes")
    assert response.status_code == 426


def test_remote_request_cannot_spoof_forwarded_https(monkeypatch):
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.delenv("CLOUDHEAL_TRUSTED_PROXY_IPS", raising=False)
    with TestClient(
        app,
        base_url="https://control-plane.example",
        headers={
            "Authorization": f"Bearer {API_ADMIN_TOKEN}",
            "X-Forwarded-Proto": "https",
        },
        client=("203.0.113.12", 12345),
    ) as client:
        response = client.get("/nodes")
    assert response.status_code == 426


def test_remote_request_cannot_spoof_forwarded_header_syntax(monkeypatch):
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.delenv("CLOUDHEAL_TRUSTED_PROXY_IPS", raising=False)
    with TestClient(
        app,
        base_url="https://control-plane.example",
        headers={
            "Authorization": f"Bearer {API_ADMIN_TOKEN}",
            "Forwarded": "for=203.0.113.14;proto=https",
        },
        client=("203.0.113.14", 12345),
    ) as client:
        response = client.get("/nodes")
    assert response.status_code == 426


def test_remote_forwarded_header_requires_an_explicit_trusted_proxy(
    monkeypatch,
):
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.setenv("CLOUDHEAL_TRUSTED_PROXY_IPS", "203.0.113.0/24")
    with TestClient(
        app,
        base_url="http://control-plane.example",
        headers={
            "Authorization": f"Bearer {API_ADMIN_TOKEN}",
            "X-Forwarded-Proto": "https",
        },
        client=("203.0.113.20", 12345),
    ) as client:
        response = client.get("/nodes")
    assert response.status_code == 200


def test_trusted_proxy_ignores_forwarded_for_for_peer_validation(monkeypatch):
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.setenv("CLOUDHEAL_TRUSTED_PROXY_IPS", "203.0.113.0/24")
    with TestClient(
        app,
        base_url="http://control-plane.example",
        headers={
            "Authorization": f"Bearer {API_ADMIN_TOKEN}",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-For": "127.0.0.1",
        },
        client=("203.0.113.20", 12345),
    ) as client:
        response = client.get("/nodes")
    assert response.status_code == 200


def test_forwarded_for_cannot_impersonate_a_trusted_proxy(monkeypatch):
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.setenv("CLOUDHEAL_TRUSTED_PROXY_IPS", "198.51.100.0/24")
    with TestClient(
        app,
        base_url="http://control-plane.example",
        headers={
            "Authorization": f"Bearer {API_ADMIN_TOKEN}",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-For": "198.51.100.25",
        },
        client=("203.0.113.20", 12345),
    ) as client:
        response = client.get("/nodes")
    assert response.status_code == 426


def test_direct_https_and_loopback_http_are_allowed(monkeypatch):
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.delenv("CLOUDHEAL_TRUSTED_PROXY_IPS", raising=False)
    with (
        TestClient(
            app,
            base_url="https://control-plane.example",
            headers={"Authorization": f"Bearer {API_ADMIN_TOKEN}"},
            client=("203.0.113.13", 12345),
        ) as https_client,
        TestClient(
            app,
            base_url="http://control-plane.example",
            headers={"Authorization": f"Bearer {API_ADMIN_TOKEN}"},
            client=("127.0.0.1", 12345),
        ) as loopback_client,
    ):
        assert https_client.get("/nodes").status_code == 200
        assert loopback_client.get("/nodes").status_code == 200


def test_supported_startup_disables_uvicorn_proxy_header_rewriting(
    monkeypatch,
):
    from cloudheal_control_plane.main import main

    monkeypatch.delenv("CLOUDHEAL_CONTROL_PLANE_HOST", raising=False)
    monkeypatch.delenv("CLOUDHEAL_TLS_CERTFILE", raising=False)
    monkeypatch.delenv("CLOUDHEAL_TLS_KEYFILE", raising=False)
    with patch("cloudheal_control_plane.main.uvicorn.run") as run:
        main()
    assert run.call_args.kwargs["proxy_headers"] is False


def test_real_uvicorn_preserves_peer_for_trusted_proxy_validation(monkeypatch):
    monkeypatch.delenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.setenv("CLOUDHEAL_TRUSTED_PROXY_IPS", "203.0.113.99")
    with _running_uvicorn(app, proxy_headers=False) as url:
        with httpx.Client(trust_env=False) as client:
            response = client.get(
                f"{url}/nodes",
                headers={
                    "Authorization": f"Bearer {API_ADMIN_TOKEN}",
                    "Host": "localhost",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-For": "203.0.113.99",
                },
            )
    assert response.status_code == 426

    monkeypatch.setenv("CLOUDHEAL_TRUSTED_PROXY_IPS", "127.0.0.1")
    with _running_uvicorn(app, proxy_headers=False) as url:
        with httpx.Client(trust_env=False) as client:
            response = client.get(
                f"{url}/nodes",
                headers={
                    "Authorization": f"Bearer {API_ADMIN_TOKEN}",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-For": "203.0.113.99",
                },
            )
    assert response.status_code == 200


def test_uvicorn_proxy_headers_middleware_rewrites_peer_before_app():
    from fastapi import FastAPI, Request

    probe_app = FastAPI()

    @probe_app.get("/peer")
    def peer(request: Request):
        return {"peer": request.client.host}

    with _running_uvicorn(
        probe_app,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
    ) as url:
        with httpx.Client(trust_env=False) as client:
            response = client.get(
                f"{url}/peer",
                headers={"X-Forwarded-For": "203.0.113.55"},
            )

    assert response.json() == {"peer": "203.0.113.55"}


def test_oversized_api_request_is_rejected():
    with TestClient(app) as client:
        response = client.post(
            "/nodes/register",
            content=b"x" * (128 * 1024 + 1),
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 413


def test_node_token_is_bound_to_registration_identity(monkeypatch):
    node_id = "node-auth-test"
    token = "test-node-token-for-node-auth-test-012345"
    _node_token_map(monkeypatch, node_id, token)
    body = {
        "node_id": "different-node",
        "hostname": "agent",
        "address": "127.0.0.1",
        "status": "healthy",
    }
    with TestClient(
        app,
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        response = client.post("/nodes/register", json=body)
    assert response.status_code == 403


def test_node_token_cannot_heartbeat_another_identity(monkeypatch):
    node_id = "node-auth-test"
    token = "test-node-token-for-node-auth-test-012345"
    _node_token_map(monkeypatch, node_id, token)
    with TestClient(
        app,
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        response = client.post(
            "/nodes/different-node/heartbeat",
            json={"system_info": {}},
        )
    assert response.status_code == 403


def test_node_registration_accepts_its_configured_identity(monkeypatch):
    node_id = "node-auth-test"
    token = "test-node-token-for-node-auth-test-012345"
    _node_token_map(monkeypatch, node_id, token)
    body = {
        "node_id": node_id,
        "hostname": "agent",
        "address": "127.0.0.1",
        "status": "healthy",
    }
    with TestClient(
        app,
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        response = client.post("/nodes/register", json=body)
    assert response.status_code == 200
    assert response.json()["node_id"] == node_id
