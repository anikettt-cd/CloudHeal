"""Authentication helpers for the Node Agent API and Control Plane client."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer


_bearer = HTTPBearer(auto_error=False)
_MIN_TOKEN_LENGTH = 32
_ALLOW_INSECURE_HTTP_VALUES = {"1", "true", "yes", "on"}
_TRUSTED_PROXY_ENV = "CLOUDHEAL_TRUSTED_PROXY_IPS"


def get_node_token() -> str:
    token = os.getenv("CLOUDHEAL_NODE_TOKEN", "")
    if len(token) < _MIN_TOKEN_LENGTH or not token.strip():
        raise RuntimeError("Node Agent authentication is not configured")
    return token


def _trusted_proxy_peer(request: Request) -> bool:
    if request.client is None:
        return False
    try:
        peer = ipaddress.ip_address(request.client.host)
        networks = tuple(
            ipaddress.ip_network(entry.strip(), strict=False)
            for entry in os.getenv(_TRUSTED_PROXY_ENV, "").split(",")
            if entry.strip()
        )
    except ValueError:
        return False
    return bool(networks) and any(peer in network for network in networks)


def _forwarded_scheme(request: Request) -> str | None:
    headers = request.headers
    unsupported_headers = {
        "forwarded",
        "x-forwarded-scheme",
        "x-url-scheme",
        "front-end-https",
    }
    if any(name.lower() in unsupported_headers for name in headers):
        return None

    values = headers.getlist("x-forwarded-proto")
    if len(values) != 1:
        return None
    scheme = values[0].strip().lower()
    if scheme not in {"http", "https"} or "," in scheme:
        return None
    return scheme


def _secure_transport_allowed(request: Request) -> bool:
    forwarded_scheme_present = any(
        name.lower()
        in {
            "forwarded",
            "x-forwarded-proto",
            "x-forwarded-scheme",
            "x-url-scheme",
            "front-end-https",
        }
        for name in request.headers
    )
    allow_insecure = (
        os.getenv("CLOUDHEAL_ALLOW_INSECURE_HTTP", "")
        .strip()
        .lower()
        in _ALLOW_INSECURE_HTTP_VALUES
    )

    if forwarded_scheme_present:
        return (
            _trusted_proxy_peer(request)
            and _forwarded_scheme(request) == "https"
        ) or allow_insecure

    if request.url.scheme.lower() == "https":
        return True

    if request.client is not None:
        try:
            if ipaddress.ip_address(request.client.host).is_loopback:
                return True
        except ValueError:
            if request.client.host.lower() == "testclient":
                return True

    return allow_insecure


async def require_node_token(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> None:
    if not _secure_transport_allowed(request):
        raise HTTPException(
            status_code=status.HTTP_426_UPGRADE_REQUIRED,
            detail="HTTPS is required for authenticated requests",
        )
    try:
        expected = hashlib.sha256(
            get_node_token().encode("utf-8")
        ).digest()
    except RuntimeError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Node Agent authentication is not configured",
        ) from None

    if (
        credentials is None
        or credentials.scheme.lower() != "bearer"
        or not hmac.compare_digest(
            hashlib.sha256(
                credentials.credentials.encode("utf-8")
            ).digest(),
            expected,
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


def validate_control_plane_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname or ""
        if (
            parsed.scheme not in {"http", "https"}
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError
        try:
            is_loopback = ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            is_loopback = hostname.lower() == "localhost"
        if (
            parsed.scheme != "https"
            and not is_loopback
            and os.getenv(
                "CLOUDHEAL_ALLOW_INSECURE_HTTP",
                "",
            ).strip().lower()
            not in _ALLOW_INSECURE_HTTP_VALUES
        ):
            raise ValueError
    except ValueError:
        raise ValueError(
            "Control Plane URL must use HTTPS except for loopback or "
            "explicitly permitted private-network HTTP"
        ) from None
    return url.rstrip("/")
