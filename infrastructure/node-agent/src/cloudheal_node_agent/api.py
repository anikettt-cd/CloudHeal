import asyncio
import logging
import os
from contextlib import asynccontextmanager

from cloudheal_node_agent.heartbeat import (
    has_recent_heartbeat,
    heartbeat_loop,
    reset_heartbeat_status,
    run_blocking_to_completion,
)
from cloudheal_node_agent.identity import get_node_id
from cloudheal_node_agent.registration import register_with_control_plane
from cloudheal_node_agent.system import get_system_info
from cloudheal_node_agent.security import require_node_token
from fastapi import Depends, FastAPI, HTTPException, status

logger = logging.getLogger(__name__)
_registered_with_control_plane = False

CONTROL_PLANE_URL = os.getenv(
    "CLOUDHEAL_CONTROL_PLANE_URL",
    "http://127.0.0.1:9000",
)

async def _register_until_success(control_plane_url: str) -> None:
    """Register in the background so startup is not blocked by CP availability."""
    global _registered_with_control_plane
    _registered_with_control_plane = False
    reset_heartbeat_status()
    delay_seconds = 2

    while True:
        try:
            await run_blocking_to_completion(
                register_with_control_plane,
                control_plane_url,
            )
            _registered_with_control_plane = True
            logger.info("Node registered with CloudHeal Control Plane")
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Node registration failed (%s); retrying in %ss",
                type(exc).__name__,
                delay_seconds,
            )

        await asyncio.sleep(delay_seconds)
        delay_seconds = min(delay_seconds * 2, 30)


async def _register_then_start_heartbeat(control_plane_url: str) -> None:
    """Register before starting periodic heartbeat communication."""
    await _register_until_success(control_plane_url)
    await heartbeat_loop(control_plane_url)


@asynccontextmanager
async def lifespan(app: FastAPI):
    lifecycle_task = asyncio.create_task(
        _register_then_start_heartbeat(CONTROL_PLANE_URL),
        name="node-registration-and-heartbeat",
    )

    try:
        yield
    finally:
        lifecycle_task.cancel()
        await asyncio.gather(lifecycle_task, return_exceptions=True)


app = FastAPI(
    title="CloudHeal Node Agent",
    version="0.1.0",
    lifespan=lifespan,
)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def ready():
    if not _registered_with_control_plane or not has_recent_heartbeat():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Node Agent Control Plane connection is not ready",
        )
    return {"status": "ready"}


@app.get("/identity", dependencies=[Depends(require_node_token)])
def identity():
    return {
        "node_id": get_node_id(),
    }


@app.get("/system", dependencies=[Depends(require_node_token)])
def system():
    return get_system_info()