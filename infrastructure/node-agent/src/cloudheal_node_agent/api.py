import asyncio
import os
from contextlib import asynccontextmanager

from cloudheal_node_agent.heartbeat import heartbeat_loop
from cloudheal_node_agent.identity import get_node_id
from cloudheal_node_agent.registration import register_with_control_plane
from cloudheal_node_agent.system import get_system_info
from fastapi import FastAPI

CONTROL_PLANE_URL = os.getenv(
    "CLOUDHEAL_CONTROL_PLANE_URL",
    "http://127.0.0.1:9000",
)

async def _register_until_success(control_plane_url: str) -> None:
    """Register in the background so startup is not blocked by CP availability."""
    delay_seconds = 2

    while True:
        try:
            await asyncio.to_thread(register_with_control_plane, control_plane_url)
            print("Node registered with CloudHeal Control Plane")
            return
        except Exception as exc:  # noqa: BLE001
            print(f"Node registration failed: {exc}; retrying in {delay_seconds}s")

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


@app.get("/identity")
def identity():
    return {
        "node_id": get_node_id(),
    }


@app.get("/system")
def system():
    return get_system_info()