import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

import httpx
from fastapi.encoders import jsonable_encoder

from cloudheal_node_agent.identity import get_node_id
from cloudheal_node_agent.security import (
    get_node_token,
    validate_control_plane_url,
)
from cloudheal_node_agent.system import get_system_info


HEARTBEAT_INTERVAL = 10
HEARTBEAT_FRESHNESS_SECONDS = 30
logger = logging.getLogger(__name__)
_last_successful_heartbeat_at: float | None = None


async def run_blocking_to_completion(
    function: Callable,
    *args: Any,
    **kwargs: Any,
) -> Any:
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        try:
            await asyncio.shield(worker)
        except Exception as exc:
            logger.error(
                "Node Agent operation failed while draining cancellation "
                "(error_type=%s)",
                type(exc).__name__,
            )
        raise


def reset_heartbeat_status() -> None:
    global _last_successful_heartbeat_at
    _last_successful_heartbeat_at = None


def has_recent_heartbeat() -> bool:
    last_success = _last_successful_heartbeat_at
    return (
        last_success is not None
        and time.monotonic() - last_success <= HEARTBEAT_FRESHNESS_SECONDS
    )


async def send_heartbeat(control_plane_url: str) -> None:
    control_plane_url = validate_control_plane_url(control_plane_url)
    node_id = get_node_id()

    system_info = await run_blocking_to_completion(get_system_info)
    payload = {
        "system_info": jsonable_encoder(system_info),
        "runtime_info": {},
    }

    response = await run_blocking_to_completion(
        httpx.post,
        f"{control_plane_url}/nodes/{node_id}/heartbeat",
        json=payload,
        headers={"Authorization": f"Bearer {get_node_token()}"},
        timeout=5.0,
    )

    response.raise_for_status()


async def heartbeat_loop(control_plane_url: str) -> None:
    global _last_successful_heartbeat_at
    while True:
        try:
            await send_heartbeat(control_plane_url)
            _last_successful_heartbeat_at = time.monotonic()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Heartbeat failed (%s)",
                type(exc).__name__,
            )

        await asyncio.sleep(HEARTBEAT_INTERVAL)