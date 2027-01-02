import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager
from typing import Any, Literal
from pydantic import BaseModel, Field, field_validator
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse, PlainTextResponse
from cloudheal_ai.exceptions import (
    CloudHealAIError,
    ProviderConfigurationError,
    ProviderError,
)
from cloudheal_control_plane.database import (
    acquire_database_usage_lock,
    check_database,
    get_connection,
    list_incident_history,
    release_database_usage_lock,
    resolve_uncertain_recovery_attempt,
)
from kubernetes.client.rest import ApiException
from kubernetes import config
from cloudheal_control_plane.providers.kubernetes.discovery import (
    KubernetesAuthenticationError,
    KubernetesAuthorizationError,
    KubernetesApiError,
    KubernetesConfigurationError,
    KubernetesConnectivityError,
    KubernetesDiscoveryError,
    KubernetesNotFoundError,
    KubernetesTimeoutError,
)
from cloudheal_control_plane.infrastructure.incident_detector import (
    detect_deployment_incident,
)
from cloudheal_control_plane.infrastructure.incident_advisor import (
    IncidentNotFoundError,
    ai_advisory_enabled,
    create_incident_advisor,
)
from cloudheal_control_plane.infrastructure.incident_monitor import (
    incident_monitor_loop,
)
from cloudheal_control_plane.infrastructure.async_utils import (
    run_blocking_to_completion,
)
from cloudheal_control_plane.persistence import recovery_attempt_store
from cloudheal_control_plane.self_healing.recovery_executor import execute_recovery
from cloudheal_control_plane.self_healing.recovery_reconciler import (
    reconcile_recovery_attempts,
)

from cloudheal_control_plane.providers.kubernetes.adapter import (
    get_deployment_status,
)
from cloudheal_control_plane.providers.kubernetes.discovery import (
    check_api_connectivity,
    discover_kubernetes_cluster,
    list_deployments as list_k8s_deployments,
    list_events as list_k8s_events,
    list_namespaces as list_k8s_namespaces,
    list_nodes as list_k8s_nodes,
    list_pods as list_k8s_pods,
    get_kubernetes_version,
)
from cloudheal_control_plane.providers.kubernetes.deployments import (
    create_deployment as create_k8s_deployment,
    create_service as create_k8s_service,
    delete_deployment as delete_k8s_deployment,
    ensure_namespace as ensure_k8s_namespace,
    scale_deployment as scale_k8s_deployment,
)

from cloudheal_control_plane.registry import (
    NodeIdentityConflictError,
    NodeRecord,
    get_node,
    get_nodes,
    heartbeat_node,
    register_node,
)
from cloudheal_control_plane.security import (
    ApiRole,
    ApiPrincipal,
    NodePrincipal,
    RequestBodyLimitMiddleware,
    RequestMetrics,
    RequestMetricsMiddleware,
    require_api_role,
    require_node_identity,
)
logger = logging.getLogger(__name__)

_read_access = Depends(require_api_role(ApiRole.READ_ONLY))
_admin_access = Depends(require_api_role(ApiRole.ADMIN))
RECOVERY_RECONCILIATION_INTERVAL_SECONDS = 15


async def _recovery_reconciliation_loop() -> None:
    while True:
        try:
            result = await run_blocking_to_completion(
                reconcile_recovery_attempts,
            )
            logger.info("Recovery reconciliation completed: %s", result)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Recovery reconciliation failed (error_type=%s)",
                type(exc).__name__,
            )
        await asyncio.sleep(RECOVERY_RECONCILIATION_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    background_tasks = []
    incident_advisor = None
    database_lock_fd = None

    try:
        try:
            if ai_advisory_enabled():
                incident_advisor = await create_incident_advisor()
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "AI advisory startup failed (error_type=%s)",
                type(exc).__name__,
            )
            incident_advisor = None
        app.state.incident_advisor = incident_advisor
        database_lock_fd = acquire_database_usage_lock()
        check_database()

        background_tasks.extend(
            (
                asyncio.create_task(
                    incident_monitor_loop(),
                    name="incident-monitor",
                ),
                asyncio.create_task(
                    _recovery_reconciliation_loop(),
                    name="recovery-reconciliation",
                ),
            )
        )
        yield
    finally:
        for task in background_tasks:
            task.cancel()

        await asyncio.gather(*background_tasks, return_exceptions=True)
        if incident_advisor is not None:
            try:
                await incident_advisor.aclose()
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "AI advisory shutdown failed (error_type=%s)",
                    type(exc).__name__,
                )
        if database_lock_fd is not None:
            release_database_usage_lock(database_lock_fd)

app = FastAPI(
    title="CloudHeal Control Plane",
    version="0.1.0",
    lifespan=lifespan,
)
request_metrics = RequestMetrics()
app.add_middleware(RequestBodyLimitMiddleware)
app.add_middleware(RequestMetricsMiddleware, metrics=request_metrics)


@app.exception_handler(sqlite3.Error)
async def database_unavailable_handler(request: Request, exc: sqlite3.Error):
    logger.error(
        "Control Plane database operation failed (error_type=%s)",
        type(exc).__name__,
    )
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": "Control Plane database is unavailable"},
    )


class NodeHeartbeat(BaseModel):
    system_info: dict[str, Any] | None = None
    runtime_info: dict[str, Any] | None = None


class KubernetesDeploymentCreate(BaseModel):
    name: str = Field(
        min_length=1,
        max_length=253,
        pattern=r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$",
    )
    image: str = Field(min_length=1, max_length=1024)
    replicas: int = Field(default=1, ge=1, le=20)
    container_port: int = Field(default=80, ge=1, le=65535)
    service_type: Literal["ClusterIP", "NodePort", "LoadBalancer"] = "NodePort"
    service_port: int = Field(default=80, ge=1, le=65535)
    target_port: int | None = Field(default=None, ge=1, le=65535)

    @field_validator("image")
    @classmethod
    def validate_image(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("image is required")
        return value


class KubernetesDeploymentScale(BaseModel):
    replicas: int = Field(ge=0, le=20)


class RecoveryAttemptResolution(BaseModel):
    reason: str = Field(min_length=10, max_length=1000)
    acknowledge_possible_duplicate: Literal[True]


@app.get("/incidents/history", dependencies=[_read_access])
def incident_history(limit: int = 50):
    """Return recent incidents and their recovery attempts."""
    try:
        return {"incidents": list_incident_history(limit)}
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid incident history limit",
        ) from exc


@app.post("/incidents/{incident_id}/advice", dependencies=[_admin_access])
async def incident_advice(incident_id: int, request: Request):
    """Run explicit, advisory-only diagnosis and planning for one incident."""
    advisor = getattr(request.app.state, "incident_advisor", None)
    if advisor is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI advisory is disabled or unavailable",
        )

    try:
        return await advisor.advise(incident_id)
    except IncidentNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Incident not found",
        ) from exc
    except KubernetesDiscoveryError as exc:
        raise _kubernetes_discovery_http_exception(exc) from exc
    except ProviderConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI advisory is unavailable",
        ) from exc
    except ProviderError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="AI provider request failed",
        ) from exc
    except CloudHealAIError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="AI advisory could not produce a valid result",
        ) from exc


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def ready():
    try:
        with get_connection() as connection:
            connection.execute("SELECT 1")
    except (OSError, sqlite3.Error):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Control Plane dependencies are not ready",
        ) from None
    return {"status": "ready"}


@app.get(
    "/metrics",
    dependencies=[_admin_access],
    response_class=PlainTextResponse,
)
def metrics():
    return request_metrics.render()


# Node endpoints


def _public_node_record(node: NodeRecord) -> NodeRecord:
    """Return a NodeRecord-compatible response without runtime metadata."""
    return node.model_copy(update={"runtime_info": {}})


@app.post("/nodes/register", response_model=NodeRecord)
def register(
    node: NodeRecord,
    principal: NodePrincipal = Depends(require_node_identity),
):
    if node.node_id != principal.node_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Node identity does not match the authenticated agent",
        )
    try:
        registered = register_node(node)
        return _public_node_record(registered)
    except NodeIdentityConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc


@app.get("/nodes", response_model=list[NodeRecord], dependencies=[_read_access])
def nodes():
    return [_public_node_record(node) for node in get_nodes()]


@app.get("/nodes/{node_id}", response_model=NodeRecord, dependencies=[_read_access])
def node(node_id: str):
    result = get_node(node_id)

    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Node not found",
        )
    return _public_node_record(result)


@app.post("/nodes/{node_id}/heartbeat", response_model=NodeRecord)
def heartbeat(
    node_id: str,
    request: NodeHeartbeat,
    principal: NodePrincipal = Depends(require_node_identity),
):
    if node_id != principal.node_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Node identity does not match the authenticated agent",
        )
    result = heartbeat_node(
        node_id,
        system_info=request.system_info,
        runtime_info=request.runtime_info,
    )

    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Node not found",
        )

    return _public_node_record(result)



@app.get(
    "/infrastructure/kubernetes/namespaces/{namespace}/deployments/{name}",
    dependencies=[_read_access],
)
def inspect_kubernetes_deployment(namespace: str, name: str):
    try:
        return get_deployment_status(
            namespace=namespace,
            name=name,
        )

    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    except KubernetesDiscoveryError as exc:
        raise _kubernetes_discovery_http_exception(exc) from exc

    except ApiException as exc:
        if exc.status == 404:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Kubernetes Deployment not found",
            ) from exc

        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Kubernetes API request failed",
        ) from exc

    except (config.ConfigException, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Kubernetes configuration is unavailable",
        ) from exc

@app.get(
    "/incidents/kubernetes/namespaces/{namespace}/deployments/{name}",
    dependencies=[_read_access],
)
def inspect_deployment_incident(namespace: str, name: str):
    try:
        return detect_deployment_incident(
            namespace=namespace,
            deployment_name=name,
        )

    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    except KubernetesDiscoveryError as exc:
        raise _kubernetes_discovery_http_exception(exc) from exc

    except ApiException as exc:
        if exc.status == 404:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Kubernetes Deployment not found",
            ) from exc

        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Kubernetes API request failed",
        ) from exc

    except (config.ConfigException, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Kubernetes configuration is unavailable",
        ) from exc


@app.post("/recovery-attempts/{attempt_id}/resolve-uncertain")
def resolve_uncertain_attempt(
    attempt_id: int,
    request: RecoveryAttemptResolution,
    http_request: Request,
    principal: ApiPrincipal = Depends(require_api_role(ApiRole.ADMIN)),
):
    try:
        result = resolve_uncertain_recovery_attempt(
            attempt_id=attempt_id,
            reason=request.reason,
            actor_role=principal.role.value,
            client_ip=(
                http_request.client.host
                if http_request.client is not None
                else None
            ),
            acknowledge_possible_duplicate=(
                request.acknowledge_possible_duplicate
            ),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not result.get("updated"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=result,
        )
    return result


@app.post(
    "/incidents/kubernetes/namespaces/{namespace}/deployments/{name}/recover",
    dependencies=[_admin_access],
)
def recover_deployment(namespace: str, name: str):
    """Attempt policy-approved recovery of a currently degraded Deployment."""

    try:
        detection = detect_deployment_incident(
            namespace=namespace,
            deployment_name=name,
        )

        if not detection.get("incident_detected"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Deployment is healthy; recovery was not started",
            )

        result = execute_recovery(
            detection,
            recovery_store=recovery_attempt_store,
        )

        if not result.get("accepted"):
            if result.get("reason_code") == "KUBERNETES_STATUS_UNAVAILABLE":
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Kubernetes status is unavailable; recovery was not started",
                )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=result,
            )

        return result

    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    except KubernetesDiscoveryError as exc:
        raise _kubernetes_discovery_http_exception(exc) from exc

    except ApiException as exc:
        if exc.status == 404:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Kubernetes Deployment not found",
            ) from exc

        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Kubernetes API request failed",
        ) from exc

    except (config.ConfigException, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Kubernetes configuration is unavailable",
        ) from exc



@app.post(
    "/infrastructure/kubernetes/namespaces/{namespace}/deployments",
    status_code=201,
    dependencies=[_admin_access],
)
def create_kubernetes_deployment(namespace: str, request: KubernetesDeploymentCreate):
    deployment_created = False
    created_deployment_name = request.name

    try:
        ensure_k8s_namespace(namespace)

        deployment = create_k8s_deployment(
            namespace=namespace,
            name=request.name,
            image=request.image,
            replicas=request.replicas,
            container_port=request.container_port,
        )
        deployment_created = True

        target_port = request.target_port or request.container_port

        service = create_k8s_service(
            namespace=namespace,
            name=request.name,
            selector={"app": request.name},
            port=request.service_port,
            target_port=target_port,
            service_type=request.service_type,
        )

        return {"deployment": deployment, "service": service}

    except ValueError as exc:
        if deployment_created:
            _cleanup_created_deployment(namespace, created_deployment_name)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    except ApiException as exc:
        if deployment_created:
            _cleanup_created_deployment(namespace, created_deployment_name)

        if exc.status == 409:
            raise HTTPException(status_code=409, detail="Kubernetes resource already exists") from exc
        raise HTTPException(status_code=502, detail="Kubernetes API request failed") from exc

    except (config.ConfigException, OSError) as exc:
        if deployment_created:
            _cleanup_created_deployment(namespace, created_deployment_name)
        raise HTTPException(status_code=503, detail="Kubernetes configuration is unavailable") from exc


def _cleanup_created_deployment(namespace: str, name: str) -> None:
    try:
        delete_k8s_deployment(namespace=namespace, name=name)
    except Exception as cleanup_exc:  # pragma: no cover - best effort
        logger.warning(
            "Failed to clean up a Deployment after partial application "
            "creation (error_type=%s)",
            type(cleanup_exc).__name__,
        )


@app.post(
    "/infrastructure/kubernetes/namespaces/{namespace}/deployments/{name}/scale",
    dependencies=[_admin_access],
)
def scale_kubernetes_deployment(namespace: str, name: str, request: KubernetesDeploymentScale):
    try:
        return scale_k8s_deployment(
            namespace=namespace,
            name=name,
            replicas=request.replicas,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ApiException as exc:
        if exc.status == 404:
            raise HTTPException(status_code=404, detail="Kubernetes Deployment not found") from exc
        raise HTTPException(status_code=502, detail="Kubernetes API request failed") from exc
    except (config.ConfigException, OSError) as exc:
        raise HTTPException(status_code=503, detail="Kubernetes configuration is unavailable") from exc


@app.delete(
    "/infrastructure/kubernetes/namespaces/{namespace}/deployments/{name}",
    dependencies=[_admin_access],
)
def delete_kubernetes_deployment(namespace: str, name: str):
    try:
        return delete_k8s_deployment(namespace=namespace, name=name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ApiException as exc:
        if exc.status == 404:
            raise HTTPException(status_code=404, detail="Kubernetes Deployment not found") from exc
        raise HTTPException(status_code=502, detail="Kubernetes API request failed") from exc
    except (config.ConfigException, OSError) as exc:
        raise HTTPException(status_code=503, detail="Kubernetes configuration is unavailable") from exc


def _kubernetes_discovery_http_exception(exc: Exception):
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, KubernetesAuthenticationError):
        return HTTPException(
            status_code=401,
            detail="Kubernetes authentication failed",
        )
    if isinstance(exc, KubernetesAuthorizationError):
        return HTTPException(
            status_code=403,
            detail="Kubernetes authorization failed",
        )
    if isinstance(exc, KubernetesConfigurationError):
        return HTTPException(status_code=503, detail="Kubernetes configuration is unavailable")
    if isinstance(exc, KubernetesConnectivityError):
        return HTTPException(status_code=503, detail="Kubernetes API server is unavailable")
    if isinstance(exc, KubernetesTimeoutError):
        return HTTPException(status_code=504, detail="Kubernetes API request timed out")
    if isinstance(exc, KubernetesNotFoundError):
        return HTTPException(status_code=404, detail="Kubernetes resource not found")
    if isinstance(exc, KubernetesApiError):
        return HTTPException(status_code=502, detail="Kubernetes API request failed")
    if isinstance(exc, KubernetesDiscoveryError):
        return HTTPException(status_code=502, detail="Kubernetes discovery failed")
    if isinstance(exc, ApiException):
        if exc.status == 404:
            return HTTPException(status_code=404, detail="Kubernetes resource not found")
        return HTTPException(status_code=502, detail="Kubernetes API request failed")
    if isinstance(exc, (config.ConfigException, OSError)):
        return HTTPException(status_code=503, detail="Kubernetes configuration is unavailable")
    return HTTPException(status_code=500, detail="Kubernetes discovery failed")


@app.get("/infrastructure/kubernetes/discovery", dependencies=[_read_access])
def discover_kubernetes_cluster_endpoint(namespace: str | None = None, include_events: bool = True):
    try:
        return discover_kubernetes_cluster(namespace=namespace, include_events=include_events)
    except Exception as exc:  # noqa: BLE001
        raise _kubernetes_discovery_http_exception(exc) from exc


@app.get("/infrastructure/kubernetes/cluster", dependencies=[_read_access])
def discover_kubernetes_cluster_alias(namespace: str | None = None, include_events: bool = True):
    try:
        return discover_kubernetes_cluster(namespace=namespace, include_events=include_events)
    except Exception as exc:  # noqa: BLE001
        raise _kubernetes_discovery_http_exception(exc) from exc


@app.get("/infrastructure/kubernetes/cluster/discovery", dependencies=[_read_access])
def discover_kubernetes_cluster_alias_2(namespace: str | None = None, include_events: bool = True):
    try:
        return discover_kubernetes_cluster(namespace=namespace, include_events=include_events)
    except Exception as exc:  # noqa: BLE001
        raise _kubernetes_discovery_http_exception(exc) from exc


@app.get("/infrastructure/kubernetes/inventory", dependencies=[_read_access])
def discover_kubernetes_inventory_endpoint(namespace: str | None = None, include_events: bool = True):
    try:
        return discover_kubernetes_cluster(namespace=namespace, include_events=include_events)
    except Exception as exc:  # noqa: BLE001
        raise _kubernetes_discovery_http_exception(exc) from exc


@app.get("/infrastructure/kubernetes/version", dependencies=[_read_access])
def get_kubernetes_version_endpoint():
    try:
        return get_kubernetes_version()
    except Exception as exc:  # noqa: BLE001
        raise _kubernetes_discovery_http_exception(exc) from exc


@app.get("/infrastructure/kubernetes/connectivity", dependencies=[_read_access])
def get_kubernetes_connectivity_endpoint():
    try:
        return check_api_connectivity()
    except Exception as exc:  # noqa: BLE001
        raise _kubernetes_discovery_http_exception(exc) from exc


@app.get("/infrastructure/kubernetes/nodes", dependencies=[_read_access])
def list_kubernetes_nodes_endpoint():
    try:
        return list_k8s_nodes()
    except Exception as exc:  # noqa: BLE001
        raise _kubernetes_discovery_http_exception(exc) from exc


@app.get("/infrastructure/kubernetes/namespaces", dependencies=[_read_access])
def list_kubernetes_namespaces_endpoint():
    try:
        return list_k8s_namespaces()
    except Exception as exc:  # noqa: BLE001
        raise _kubernetes_discovery_http_exception(exc) from exc


@app.get("/infrastructure/kubernetes/pods", dependencies=[_read_access])
def list_kubernetes_pods_endpoint(namespace: str | None = None):
    try:
        return list_k8s_pods(namespace=namespace)
    except Exception as exc:  # noqa: BLE001
        raise _kubernetes_discovery_http_exception(exc) from exc


@app.get("/infrastructure/kubernetes/deployments", dependencies=[_read_access])
def list_kubernetes_deployments_endpoint(namespace: str | None = None):
    try:
        return list_k8s_deployments(namespace=namespace)
    except Exception as exc:  # noqa: BLE001
        raise _kubernetes_discovery_http_exception(exc) from exc


@app.get("/infrastructure/kubernetes/events", dependencies=[_read_access])
def list_kubernetes_events_endpoint(namespace: str | None = None):
    try:
        return list_k8s_events(namespace=namespace)
    except Exception as exc:  # noqa: BLE001
        raise _kubernetes_discovery_http_exception(exc) from exc
