import asyncio
from unittest.mock import patch

from cloudheal_node_agent import api


def test_register_until_success_retries(monkeypatch):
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
