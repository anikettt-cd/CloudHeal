import asyncio
import logging
from collections.abc import Callable
from typing import Any


logger = logging.getLogger(__name__)


async def run_blocking_to_completion(
    function: Callable,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Wait for an in-flight worker thread before propagating cancellation."""
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        try:
            await asyncio.shield(worker)
        except Exception as exc:
            logger.error(
                "Background operation failed while draining cancellation "
                "(error_type=%s)",
                type(exc).__name__,
            )
        raise
