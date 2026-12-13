"""Composed invocation-kernel evidence for registry deadline and capacity recovery."""

import asyncio
import json
import threading
import time
from unittest.mock import patch

import pytest

from tools.manifests import (
    get_all_manifests,
    make_manifest,
    register_manifest,
    set_active_tools,
)
from tools.manifests import (
    get_manifest as real_get_manifest,
)
from tools.operations import OperationRegistry
from tools.storage import register_storage_tools


def _activate(name: str, *, timeout_ms: int) -> None:
    manifest = make_manifest(name, timeout_ms=timeout_ms)
    manifest["concurrency"] = {"limit": 1, "scope": "capability"}
    manifest["extensions"]["target_binding"] = {
        "kind": "deployment-resource",
        "target": "runtime",
        "revalidation": "per-invocation",
    }
    active = set(get_all_manifests(active_only=True))
    register_manifest(name, manifest)
    set_active_tools(active | {name})


def _storage_tool(delay: list[float]):
    async def tool() -> str:
        time.sleep(delay[0])
        return json.dumps({"success": True})

    tool.__module__ = "tools.storage"
    return tool


def _envelope_code(payload: str) -> str | None:
    data = json.loads(payload)
    if data.get("success") is True:
        return None
    return (data.get("error") or {}).get("code")


@pytest.mark.asyncio
async def test_deadline_keeps_permit_until_worker_finishes_then_recovers() -> None:
    name = "test_registry_deadline_permit"
    _activate(name, timeout_ms=300)
    delay = [0.9]
    operation = OperationRegistry().register(name, _storage_tool(delay))

    first = await operation.fn()
    assert _envelope_code(first) == "DEADLINE_EXCEEDED"

    # The worker is still running, so its single permit must not be released early.
    second = await operation.fn()
    assert _envelope_code(second) == "BUSY"

    await asyncio.sleep(0.95)
    delay[0] = 0.0
    third = await operation.fn()
    assert _envelope_code(third) is None


@pytest.mark.asyncio
async def test_cancellation_releases_capacity_after_worker_completes() -> None:
    name = "test_registry_cancel_permit"
    _activate(name, timeout_ms=400)
    delay = [0.6]
    operation = OperationRegistry().register(name, _storage_tool(delay))

    task = asyncio.create_task(operation.fn())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The worker still owns its permit until it actually ends: a second call
    # cannot acquire it before its own short budget expires.
    busy = await operation.fn()
    assert _envelope_code(busy) == "BUSY"

    await asyncio.sleep(0.3)
    delay[0] = 0.0
    recovered = await operation.fn()
    assert _envelope_code(recovered) is None


@pytest.mark.asyncio
async def test_independent_operation_remains_available_during_slow_read() -> None:
    slow = "test_registry_slow_for_isolation"
    fast = "test_registry_fast_for_isolation"
    _activate(slow, timeout_ms=5_000)
    _activate(fast, timeout_ms=5_000)
    slow_delay = [0.8]
    slow_op = OperationRegistry().register(slow, _storage_tool(slow_delay))
    fast_op = OperationRegistry().register(fast, _storage_tool([0.0]))

    task = asyncio.create_task(slow_op.fn())
    await asyncio.sleep(0.05)

    started = time.monotonic()
    independent = await fast_op.fn()
    elapsed = time.monotonic() - started

    assert _envelope_code(independent) is None
    assert elapsed < 0.3, "an unrelated operation was blocked by a slow registry read"
    assert _envelope_code(await task) is None


class _SlowSession:
    def __init__(self) -> None:
        self.closed = False
        self.closed_event = threading.Event()

    def request(self, command):
        time.sleep(0.6)
        return []

    def close(self) -> None:
        self.closed = True
        self.closed_event.set()


@pytest.mark.asyncio
async def test_slow_registry_connect_is_bounded_and_cleaned_up() -> None:
    name = "get_entity_registry"

    created: list[_SlowSession] = []

    def slow_connect(ha_url, ha_token, **kwargs):
        session = _SlowSession()
        created.append(session)
        time.sleep(0.6)
        return session

    def manifest_with_short_timeout(tool_name):
        manifest = real_get_manifest(tool_name)
        assert manifest is not None
        manifest = json.loads(json.dumps(manifest))
        manifest["extensions"]["timeout_ms"] = 300
        return manifest

    class MockMCP:
        def __init__(self):
            self._tools = {}

        def tool(self):
            def decorator(func):
                self._tools[func.__name__] = func
                return func

            return decorator

    mcp = MockMCP()
    register_storage_tools(mcp, "/synthetic/ha-config", "http://ha", "token")
    operation = OperationRegistry().register(name, mcp._tools[name])

    with (
        patch("tools.manifests.get_manifest", side_effect=manifest_with_short_timeout),
        patch("tools.ws_transport.HaWebSocketSession.connect", side_effect=slow_connect),
    ):
        payload = await operation.fn()
    assert _envelope_code(payload) == "DEADLINE_EXCEEDED"

    # The abandoned worker finishes on its own and closes the session, even
    # though connect (0.6 s) and request (0.6 s) outlive the caller deadline.
    assert await asyncio.to_thread(created[0].closed_event.wait, 3.0), (
        "abandoned registry session was never closed"
    )
