"""Operation registry hardening for blocking coroutine adapters."""

import asyncio
import json
import time

import pytest

from tools.invocation import InvocationError
from tools.manifests import get_all_manifests, make_manifest, register_manifest, set_active_tools
from tools.operations import OperationRegistry


def _register(name: str) -> None:
    manifest = make_manifest(name, timeout_ms=1000)
    manifest["extensions"]["target_binding"] = {
        "kind": "deployment-resource",
        "target": "runtime",
        "revalidation": "per-invocation",
    }
    active = set(get_all_manifests(active_only=True))
    register_manifest(name, manifest)
    set_active_tools(active | {name})


@pytest.mark.asyncio
async def test_storage_coroutine_blocking_io_does_not_block_server_event_loop() -> None:
    name = "test_blocking_storage_coroutine"
    _register(name)

    async def blocking_tool() -> str:
        time.sleep(0.2)
        return json.dumps({"success": True})

    blocking_tool.__module__ = "tools.storage"
    registry = OperationRegistry()
    operation = registry.register(name, blocking_tool)
    started = time.monotonic()
    invocation = asyncio.create_task(operation.fn())
    await asyncio.sleep(0.03)
    elapsed = time.monotonic() - started
    assert elapsed < 0.12, "blocking adapter stalled the shared event loop"
    result = json.loads(await invocation)
    assert result["success"] is True


@pytest.mark.asyncio
async def test_inactive_tool_invocation_returns_error_envelope_not_exception() -> None:
    """A rejected invocation must answer JSON, never raise past the registry.

    An unanswered stdio client hangs: the transport sends no response when the
    wrapped operation raises, so the kernel rejection has to become a typed
    ``{"success": false, ...}`` envelope.
    """
    name = "test_inactive_envelope_tool"
    _register(name)
    set_active_tools(set(get_all_manifests(active_only=True)) - {name})

    async def tool() -> str:
        raise AssertionError("inactive tool must never execute")

    tool.__module__ = "tools.storage"
    registry = OperationRegistry()
    operation = registry.register(name, tool)
    result = json.loads(await operation.fn())

    assert result["success"] is False
    assert result["error"]["code"] == "UNAVAILABLE_DEPENDENCY"
    assert "message" in result["error"]


@pytest.mark.asyncio
async def test_sync_kernel_rejection_returns_error_envelope() -> None:
    name = "test_sync_envelope_tool"
    _register(name)

    def sync_tool() -> str:
        raise InvocationError("BACKEND_UNAVAILABLE", "Home Assistant backend is unavailable")

    registry = OperationRegistry()
    operation = registry.register(name, sync_tool)
    result = json.loads(operation.fn())

    assert result["success"] is False
    assert result["error"]["code"] == "BACKEND_UNAVAILABLE"
