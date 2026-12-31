"""Environment-managed API credentials and authorization dependencies."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import threading
import time
from collections import Counter
from collections import OrderedDict, deque
from dataclasses import dataclass
from enum import StrEnum
from typing import Callable
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.types import ASGIApp, Message, Receive, Scope, Send


_bearer = HTTPBearer(auto_error=False)
_AUTH_FAILURE_WINDOW_SECONDS = 60.0
_AUTH_FAILURE_LIMIT = 20
_AUTH_FAILURE_CLIENT_LIMIT = 2048
_TOKEN_MIN_LENGTH = 32
_INSECURE_HTTP_VALUES = {"1", "true", "yes", "on"}
_TRUSTED_PROXY_ENV = "CLOUDHEAL_TRUSTED_PROXY_IPS"
MAX_API_REQUEST_BODY_BYTES = 128 * 1024


class ApiRole(StrEnum):
    READ_ONLY = "read-only"
    ADMIN = "admin"


@dataclass(frozen=True)
class ApiPrincipal:
    role: ApiRole


@dataclass(frozen=True)
class NodePrincipal:
    node_id: str


class _AuthenticationFailureLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures: OrderedDict[str, deque[float]] = OrderedDict()

    def record_failure(self, client_id: str) -> float | None:
        now = time.monotonic()
        cutoff = now - _AUTH_FAILURE_WINDOW_SECONDS
        with self._lock:
            for key in tuple(self._failures):
                events = self._failures[key]
                while events and events[0] <= cutoff:
                    events.popleft()
                if not events:
                    del self._failures[key]

            events = self._failures.get(client_id)
            if events is None:
                if len(self._failures) >= _AUTH_FAILURE_CLIENT_LIMIT:
                    self._failures.popitem(last=False)
                events = deque()
                self._failures[client_id] = events
            else:
                self._failures.move_to_end(client_id)

            if len(events) >= _AUTH_FAILURE_LIMIT:
                return max(
                    1.0,
                    events[0] + _AUTH_FAILURE_WINDOW_SECONDS - now,
                )
            events.append(now)
            return None

    def clear(self, client_id: str) -> None:
        with self._lock:
            self._failures.pop(client_id, None)


_failure_limiter = _AuthenticationFailureLimiter()


def reset_auth_failure_limiter() -> None:
    with _failure_limiter._lock:
        _failure_limiter._failures.clear()


class RequestBodyLimitMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        max_body_size: int = MAX_API_REQUEST_BODY_BYTES,
    ) -> None:
        self.app = app
        self.max_body_size = max_body_size

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        if (
            scope["type"] != "http"
            or scope.get("method") not in {"POST", "PUT", "PATCH"}
        ):
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", ()))
        raw_length = headers.get(b"content-length")
        if raw_length is not None:
            try:
                content_length = int(raw_length)
            except ValueError:
                content_length = 0
            if content_length > self.max_body_size:
                await self._reject(send)
                return

        messages: list[Message] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                messages.append(message)
                break
            size += len(message.get("body", b""))
            if size > self.max_body_size:
                await self._reject(send)
                return
            messages.append(message)
            if not message.get("more_body", False):
                break

        async def replay_receive() -> Message:
            if messages:
                return messages.pop(0)
            return await receive()

        await self.app(scope, replay_receive, send)

    @staticmethod
    async def _reject(send: Send) -> None:
        body = b'{"detail":"Request body exceeds the allowed size"}'
        await send(
            {
                "type": "http.response.start",
                "status": status.HTTP_413_CONTENT_TOO_LARGE,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": body,
            }
        )


class RequestMetrics:
    """Keep process-local HTTP counters with bounded label cardinality."""

    _METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
    _LATENCY_BUCKETS = (
        0.005,
        0.01,
        0.025,
        0.05,
        0.1,
        0.25,
        0.5,
        1.0,
        2.5,
        5.0,
    )

    def __init__(self) -> None:
        self._counts: Counter[tuple[str, int]] = Counter()
        self._latency_counts: Counter[tuple[str, int, float | None]] = Counter()
        self._latency_sums: Counter[tuple[str, int]] = Counter()
        self._lock = threading.Lock()

    def record(
        self,
        method: str,
        response_status: int,
        duration_seconds: float,
    ) -> None:
        bounded_method = method.upper()
        if bounded_method not in self._METHODS:
            bounded_method = "OTHER"
        with self._lock:
            self._counts[(bounded_method, response_status)] += 1
            self._latency_sums[(bounded_method, response_status)] += (
                duration_seconds
            )
            for bucket in self._LATENCY_BUCKETS:
                if duration_seconds <= bucket:
                    self._latency_counts[
                        (bounded_method, response_status, bucket)
                    ] += 1
            self._latency_counts[
                (bounded_method, response_status, None)
            ] += 1

    def render(self) -> str:
        with self._lock:
            counts = sorted(self._counts.items())
            latency_counts = dict(self._latency_counts)
            latency_sums = dict(self._latency_sums)
        lines = [
            "# HELP cloudheal_http_requests_total HTTP responses by method and status.",
            "# TYPE cloudheal_http_requests_total counter",
        ]
        lines.extend(
            'cloudheal_http_requests_total{method="%s",status="%s"} %s'
            % (method, response_status, count)
            for (method, response_status), count in counts
        )
        lines.extend(
            [
                "# HELP cloudheal_http_request_duration_seconds HTTP request processing duration.",
                "# TYPE cloudheal_http_request_duration_seconds histogram",
            ]
        )
        for (method, response_status), _count in counts:
            for bucket in self._LATENCY_BUCKETS:
                count = latency_counts.get(
                    (method, response_status, bucket),
                    0,
                )
                lines.append(
                    'cloudheal_http_request_duration_seconds_bucket{method="%s",status="%s",le="%s"} %s'
                    % (method, response_status, bucket, count)
                )
            lines.append(
                'cloudheal_http_request_duration_seconds_bucket{method="%s",status="%s",le="+Inf"} %s'
                % (
                    method,
                    response_status,
                    latency_counts.get(
                        (method, response_status, None),
                        0,
                    ),
                )
            )
            lines.append(
                'cloudheal_http_request_duration_seconds_sum{method="%s",status="%s"} %s'
                % (
                    method,
                    response_status,
                    latency_sums.get((method, response_status), 0.0),
                )
            )
            lines.append(
                'cloudheal_http_request_duration_seconds_count{method="%s",status="%s"} %s'
                % (
                    method,
                    response_status,
                    latency_counts.get(
                        (method, response_status, None),
                        0,
                    ),
                )
            )
        return "\n".join(lines) + "\n"


class RequestMetricsMiddleware:
    def __init__(self, app: ASGIApp, metrics: RequestMetrics) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        if scope["type"] != "http" or scope.get("path") == "/metrics":
            await self.app(scope, receive, send)
            return

        request_started_at = time.perf_counter()

        async def record_response(message: Message) -> None:
            if message["type"] == "http.response.start":
                self.metrics.record(
                    scope.get("method", "OTHER"),
                    message["status"],
                    time.perf_counter() - request_started_at,
                )
            await send(message)

        await self.app(scope, receive, record_response)


def _client_id(request: Request) -> str:
    if request.client is None:
        return "unknown"
    return request.client.host


def _authentication_failure(request: Request) -> HTTPException:
    client_id = _client_id(request)
    retry_after = _failure_limiter.record_failure(client_id)
    if retry_after is not None:
        return HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many authentication attempts",
            headers={"Retry-After": str(int(retry_after + 0.999))},
        )
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing bearer token",
        headers={"WWW-Authenticate": "Bearer"},
    )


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
        in _INSECURE_HTTP_VALUES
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


def _require_secure_transport(request: Request) -> None:
    if not _secure_transport_allowed(request):
        raise HTTPException(
            status_code=status.HTTP_426_UPGRADE_REQUIRED,
            detail="HTTPS is required for authenticated requests",
        )


def _configured_api_credentials() -> tuple[tuple[bytes, ApiRole], ...]:
    raw = os.getenv("CLOUDHEAL_API_TOKENS", "").strip()
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API authentication is not configured",
        )

    try:
        configured = json.loads(raw)
        if not isinstance(configured, list) or not configured:
            raise ValueError
        credentials: list[tuple[bytes, ApiRole]] = []
        seen: set[bytes] = set()
        for item in configured:
            if not isinstance(item, dict):
                raise ValueError
            token = item.get("token")
            role = ApiRole(item.get("role"))
            if (
                not isinstance(token, str)
                or len(token) < _TOKEN_MIN_LENGTH
                or not token.strip()
            ):
                raise ValueError
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            if digest in seen:
                raise ValueError
            seen.add(digest)
            credentials.append((digest, role))
    except (TypeError, ValueError, json.JSONDecodeError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API authentication configuration is invalid",
        ) from None
    return tuple(credentials)


def _configured_node_credentials() -> dict[str, bytes]:
    raw = os.getenv("CLOUDHEAL_NODE_TOKENS", "").strip()
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Node authentication is not configured",
        )

    try:
        configured = json.loads(raw)
        if not isinstance(configured, dict) or not configured:
            raise ValueError
        credentials: dict[str, bytes] = {}
        for node_id, token in configured.items():
            if (
                not isinstance(node_id, str)
                or not node_id.strip()
                or len(node_id) > 128
                or not isinstance(token, str)
                or len(token) < _TOKEN_MIN_LENGTH
                or not token.strip()
            ):
                raise ValueError
            credentials[node_id] = hashlib.sha256(
                token.encode("utf-8")
            ).digest()
    except (TypeError, ValueError, json.JSONDecodeError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Node authentication configuration is invalid",
        ) from None
    return credentials


def require_api_role(minimum_role: ApiRole) -> Callable:
    async def verify(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    ) -> ApiPrincipal:
        _require_secure_transport(request)
        configured = _configured_api_credentials()
        client_id = _client_id(request)
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise _authentication_failure(request)

        supplied = hashlib.sha256(
            credentials.credentials.encode("utf-8")
        ).digest()
        matched_role: ApiRole | None = None
        for expected, role in configured:
            if hmac.compare_digest(supplied, expected):
                matched_role = role
        if matched_role is None:
            raise _authentication_failure(request)

        _failure_limiter.clear(client_id)
        if (
            minimum_role == ApiRole.ADMIN
            and matched_role != ApiRole.ADMIN
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions",
            )
        return ApiPrincipal(role=matched_role)

    return verify


async def require_node_identity(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> NodePrincipal:
    _require_secure_transport(request)
    configured = _configured_node_credentials()
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _authentication_failure(request)

    supplied = hashlib.sha256(
        credentials.credentials.encode("utf-8")
    ).digest()
    matched_node_id: str | None = None
    for node_id, expected in configured.items():
        if hmac.compare_digest(supplied, expected):
            matched_node_id = node_id
    if matched_node_id is None:
        raise _authentication_failure(request)

    _failure_limiter.clear(_client_id(request))
    return NodePrincipal(node_id=matched_node_id)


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
            not in _INSECURE_HTTP_VALUES
        ):
            raise ValueError
    except ValueError:
        raise ValueError(
            "Control Plane URL must use HTTPS except for loopback or "
            "explicitly permitted private-network HTTP"
        ) from None
    return url.rstrip("/")
