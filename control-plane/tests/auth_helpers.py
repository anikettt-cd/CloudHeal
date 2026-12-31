import json


API_VIEWER_TOKEN = "test-viewer-token-0123456789-abcdefgh"
API_ADMIN_TOKEN = "test-admin-token-0123456789-abcdefgh"


def api_headers(role: str = "admin") -> dict[str, str]:
    token = (
        API_ADMIN_TOKEN
        if role == "admin"
        else API_VIEWER_TOKEN
    )
    return {"Authorization": f"Bearer {token}"}


def node_headers(monkeypatch, node_id: str) -> dict[str, str]:
    token = f"test-node-token-for-{node_id}-0123456789"
    monkeypatch.setenv(
        "CLOUDHEAL_NODE_TOKENS",
        json.dumps({node_id: token}),
    )
    return {"Authorization": f"Bearer {token}"}
