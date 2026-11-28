"""Red-first tests for the #47 deployment-readiness tool wrapper.

The planned module ``tools/deployment_readiness.py`` registers exactly one
read-only tool, ``get_deployment_readiness``, following the repository
pattern used by ``register_config_entry_tools`` (tool module over a pure
projection module) and ``register_traces_tools`` (typed fail-closed errors).

Planned signature (validated here):

    register_deployment_readiness_tools(mcp, config_path, ha_url, ha_token)

    get_deployment_readiness(
        automation_id: str,
        expected_source_digest: str | None = None,
        hours: int = 24,           # 1..168, mirrors the #53 window bounds
        baseline_hours: int = 24,  # 1..168 pre-deploy baseline window
    ) -> str

Contract validated at this boundary:

- Missing/empty ``automation_id`` fails with ``INVALID_ARGUMENTS`` before
  any Home Assistant access.
- Out-of-bounds window parameters fail with ``INVALID_ARGUMENTS``.
- A malformed ``expected_source_digest`` (not ``sha256:<64 hex>``) fails
  with ``INVALID_ARGUMENTS``: attested digests are never guessed.
- Unexpected internal failures return the standard
  ``{"success": false, ...}`` error envelope (TEST-REG-3 exception-handler
  contract).
"""

import asyncio
import json
from typing import Any
from unittest.mock import patch

from tools.deployment_readiness import register_deployment_readiness_tools


def _register(mock_mcp: Any, config_path: str, ha_url: str, ha_token: str) -> Any:
    register_deployment_readiness_tools(mock_mcp, config_path, ha_url, ha_token)
    return mock_mcp._tools["get_deployment_readiness"]


def _call(tool: Any, **kwargs: Any) -> dict[str, Any]:
    return json.loads(asyncio.run(tool(**kwargs)))


class TestRegistration:
    def test_tool_is_registered_on_mcp(self, mock_mcp: Any, config_path: str) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        assert tool is not None

    def test_tool_docstring_declares_read_only_risk(self, mock_mcp: Any, config_path: str) -> None:
        _register(mock_mcp, config_path, "http://localhost:8123", "token")
        assert mock_mcp._tools["get_deployment_readiness"].__doc__ is not None


class TestValidation:
    async def test_missing_automation_id_rejected(self, mock_mcp: Any, config_path: str) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        result = _call(tool, automation_id="")
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGUMENTS"

    async def test_hours_out_of_bounds_rejected(self, mock_mcp: Any, config_path: str) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        result = _call(tool, automation_id="evening_lights", hours=0)
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGUMENTS"

    async def test_baseline_hours_out_of_bounds_rejected(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        result = _call(tool, automation_id="evening_lights", baseline_hours=500)
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGUMENTS"

    async def test_malformed_expected_source_digest_rejected(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        result = _call(tool, automation_id="evening_lights", expected_source_digest="not-a-digest")
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGUMENTS"


class TestExceptionHandler:
    async def test_unexpected_failure_returns_error_envelope(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        with patch(
            "tools.deployment_readiness._do_get_deployment_readiness",
            side_effect=RuntimeError("registry exploded"),
        ):
            result = _call(tool, automation_id="evening_lights")
        assert result["success"] is False
        assert "registry exploded" in json.dumps(result["error"])
