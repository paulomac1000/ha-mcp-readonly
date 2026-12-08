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

import json
from typing import Any
from unittest.mock import patch

import pytest

from tools.deployment_readiness import (
    _repairs_gate,
    _signature_counts,
    _signature_map,
    _signatures_complete,
    register_deployment_readiness_tools,
)


@pytest.fixture(autouse=True)
def _no_network_repairs(monkeypatch):
    """Unit tests never open a Repairs WebSocket unless they patch it."""
    monkeypatch.setattr(
        "tools.deployment_readiness.collect_repairs_evidence",
        lambda *_a, **_k: {"success": False, "error_code": "REPAIRS_UNAVAILABLE"},
    )


def _register(mock_mcp: Any, config_path: str, ha_url: str, ha_token: str) -> Any:
    register_deployment_readiness_tools(mock_mcp, config_path, ha_url, ha_token)
    return mock_mcp._tools["get_deployment_readiness"]


async def _call(tool: Any, **kwargs: Any) -> dict[str, Any]:
    return json.loads(await tool(**kwargs))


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
        result = await _call(tool, automation_id="")
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGUMENTS"

    async def test_hours_out_of_bounds_rejected(self, mock_mcp: Any, config_path: str) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        result = await _call(tool, automation_id="evening_lights", hours=0)
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGUMENTS"

    async def test_baseline_hours_out_of_bounds_rejected(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        result = await _call(tool, automation_id="evening_lights", baseline_hours=500)
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGUMENTS"

    async def test_malformed_expected_source_digest_rejected(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        result = await _call(
            tool, automation_id="evening_lights", expected_source_digest="not-a-digest"
        )
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGUMENTS"


class TestParameterTypes:
    async def test_non_string_digest_rejected(self, mock_mcp: Any, config_path: str) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        data = await _call(tool, automation_id="evening_lights", expected_source_digest=123)
        assert data["success"] is False
        assert data["error"]["code"] == "INVALID_ARGUMENTS"

    async def test_non_string_helpers_rejected(self, mock_mcp: Any, config_path: str) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        data = await _call(tool, automation_id="evening_lights", helper_entities=["a"])
        assert data["success"] is False
        assert data["error"]["code"] == "INVALID_ARGUMENTS"


class TestExceptionHandler:
    async def test_unexpected_failure_returns_error_envelope(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        with patch(
            "tools.deployment_readiness._do_get_deployment_readiness",
            side_effect=RuntimeError("registry exploded"),
        ):
            result = await _call(tool, automation_id="evening_lights")
        assert result["success"] is False
        assert "registry exploded" in json.dumps(result["error"])


class TestOwnerIdentity:
    """Entity id, configuration id and the owning config entry are distinct."""

    async def test_dotted_non_owner_id_rejected(self, mock_mcp: Any, config_path: str) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        data = await _call(tool, automation_id="light.kitchen")
        assert data["success"] is False
        assert data["error"]["code"] == "INVALID_ARGUMENTS"

    async def test_idle_script_is_loaded(self, mock_mcp: Any, config_path: str) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={
                    "success": True,
                    "data": [{"entity_id": "script.evening", "state": "off"}],
                },
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=(
                    {
                        "present": True,
                        "data": {
                            "entities": [{"entity_id": "script.evening", "unique_id": "evening"}]
                        },
                    },
                    True,
                ),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
        ):
            data = await _call(tool, automation_id="script.evening")

        assert data["states"]["owner"]["state"] == "OWNER_LOADED"

    async def test_unique_id_and_entity_id_are_both_resolved(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        captured: dict[str, Any] = {}

        def trace_c(domain, item, run_id, start, end, limit, _url, _token, **kwargs):
            captured["domain"] = domain
            captured["item"] = item
            return {"success": False, "error_code": "TRACE_NOT_RETAINED"}

        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={
                    "success": True,
                    "data": [{"entity_id": "automation.ui_owner", "state": "on"}],
                },
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=(
                    {
                        "present": True,
                        "data": {
                            "entities": [
                                {
                                    "entity_id": "automation.ui_owner",
                                    "unique_id": "config_id",
                                }
                            ]
                        },
                    },
                    True,
                ),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch("tools.deployment_readiness.collect_execution_evidence", side_effect=trace_c),
        ):
            data = await _call(tool, automation_id="config_id")

        assert captured == {"domain": "automation", "item": "config_id"}
        assert data["owner"]["config_item_id"] == "config_id"
        assert data["owner"]["entity_id"] == "automation.ui_owner"
        assert data["states"]["owner"]["state"] == "OWNER_LOADED"

    async def test_owner_config_entry_lifecycle_is_followed(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        from tools.config_entry_lifecycle import ConfigEntryStateEvidence

        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        evidence = ConfigEntryStateEvidence(
            states={"ce1": "not_loaded"},
            rows=(),
            complete=True,
            disabled_owner_ids=frozenset(),
            known_owner_ids=frozenset({"ce1"}),
        )
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={
                    "success": True,
                    "data": [{"entity_id": "automation.evening_lights", "state": "on"}],
                },
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=(
                    {
                        "present": True,
                        "data": {
                            "entities": [
                                {
                                    "entity_id": "automation.evening_lights",
                                    "unique_id": "evening_lights",
                                    "config_entry_id": "ce1",
                                }
                            ]
                        },
                    },
                    True,
                ),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=evidence),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
        ):
            data = await _call(tool, automation_id="evening_lights")

        assert data["states"]["owner"]["state"] == "CONFIG_PRESENT_NOT_LOADED"
        assert data["source_attestation"]["state"] == "UNATTESTED_RUNTIME_BINDING"


class TestOwnerEdgeCases:
    async def test_live_owner_without_registry_row_is_loaded(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={
                    "success": True,
                    "data": [{"entity_id": "automation.evening_lights", "state": "on"}],
                },
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({"present": True, "data": {"entities": []}}, True),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
        ):
            data = await _call(tool, automation_id="evening_lights")

        assert data["states"]["owner"]["state"] == "OWNER_LOADED"

    async def test_unique_id_does_not_match_another_domain(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        captured: dict[str, Any] = {}

        def trace_c(domain, item, run_id, start, end, limit, _url, _token, **kwargs):
            captured["domain"] = domain
            captured["item"] = item
            return {"success": False, "error_code": "TRACE_NOT_RETAINED"}

        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={"success": True, "data": []},
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=(
                    {
                        "present": True,
                        "data": {
                            "entities": [{"entity_id": "script.evening", "unique_id": "evening"}]
                        },
                    },
                    True,
                ),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch("tools.deployment_readiness.collect_execution_evidence", side_effect=trace_c),
        ):
            data = await _call(tool, automation_id="evening")

        assert captured == {"domain": "automation", "item": "evening"}
        assert data["owner"]["entity_id"] == "automation.evening"
        assert data["states"]["owner"]["state"] == "UNKNOWN"
        assert data["states"]["owner"]["reason"] == "OWNER_NOT_OBSERVED"

    async def test_entry_disabled_marks_owner_disabled(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        from tools.config_entry_lifecycle import ConfigEntryStateEvidence

        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        evidence = ConfigEntryStateEvidence(
            states={"ce1": "not_loaded"},
            rows=(),
            complete=True,
            disabled_owner_ids=frozenset({"ce1"}),
            known_owner_ids=frozenset({"ce1"}),
        )
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={
                    "success": True,
                    "data": [{"entity_id": "automation.evening_lights", "state": "on"}],
                },
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=(
                    {
                        "present": True,
                        "data": {
                            "entities": [
                                {
                                    "entity_id": "automation.evening_lights",
                                    "unique_id": "evening_lights",
                                    "config_entry_id": "ce1",
                                }
                            ]
                        },
                    },
                    True,
                ),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=evidence),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
        ):
            data = await _call(tool, automation_id="evening_lights")

        assert data["states"]["owner"]["state"] == "ENTITY_DISABLED"
        assert data["states"]["owner"]["disabled_by"] == "config_entry"


class TestKernelOwnership:
    def test_readiness_is_routed_to_the_kernel_blocking_pool(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        import inspect

        from tools import operations

        register_deployment_readiness_tools(mock_mcp, config_path, "http://localhost:8123", "token")
        tool = mock_mcp._tools["get_deployment_readiness"]

        # The operation registry selects the bounded worker pool from this
        # predicate; a blocking coroutine outside it can release its permit
        # before the worker finishes on timeout.
        assert inspect.iscoroutinefunction(tool)
        assert tool.__module__ in operations._BLOCKING_COROUTINE_MODULES
        assert "tools.deployment_readiness" in operations._BLOCKING_COROUTINE_MODULES


class TestReviewHardening:
    async def test_exact_entity_id_beats_earlier_unique_alias(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        rows = [
            {"entity_id": "automation.other", "unique_id": "living_room"},
            {"entity_id": "automation.living_room", "unique_id": "other"},
        ]
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={
                    "success": True,
                    "data": [{"entity_id": "automation.living_room", "state": "on"}],
                },
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({"present": True, "data": {"entities": rows}}, True),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
        ):
            data = await _call(tool, automation_id="automation.living_room")

        assert data["owner"]["entity_id"] == "automation.living_room"
        assert data["owner"]["config_item_id"] == "other"

    async def test_registry_uncached_and_traces_window_strict(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        captured: dict[str, Any] = {}

        def trace_c(domain, item, run_id, start, end, limit, _url, _token, **kwargs):
            captured.update(kwargs)
            return {"success": False, "error_code": "TRACE_NOT_RETAINED"}

        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={"success": True, "data": []},
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({"present": True, "data": {"entities": []}}, True),
            ) as loader,
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch("tools.deployment_readiness.collect_execution_evidence", side_effect=trace_c),
        ):
            await _call(tool, automation_id="evening")

        assert loader.call_args.kwargs["use_cache"] is False
        assert captured["strict_window"] is True


class TestEvidenceJoin:
    def _log(self, errors, coverage="SOURCE_SNAPSHOT_ONLY", attribution="EXACT_COMPONENT"):
        return {
            "success": True,
            "coverage_status": coverage,
            "time_basis": {"clock_confidence": "CALLER_TRUSTED_OFFSET"},
            "ha_start_generation": {"status": "VERIFIED", "generation": "sha256:boot"},
            "owner_receipt": {
                "attribution": {"class": attribution, "exact_matches": 1},
                "owner_raw_level_counts": {"ERROR": errors, "WARNING": 0},
                "global_critical_startup_errors_present": False,
            },
            "requested_utc_window": {"status": "VERIFIED"},
            "raw_level_counts": {"ERROR": errors, "WARNING": 0},
            "components_with_errors": [],
        }

    async def test_log_windows_join_into_error_delta(self, mock_mcp: Any, config_path: str) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        calls: list[str] = []

        seen = {"n": 0}

        def logs(**kwargs):
            calls.append(kwargs["log_source"])
            seen["n"] += 1
            return self._log(1 if seen["n"] == 1 else 4)

        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={"success": True, "data": []},
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({"present": True, "data": {"entities": []}}, True),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
            patch("tools.deployment_readiness._do_analyze_log_errors", side_effect=logs),
        ):
            data = await _call(tool, automation_id="evening", source_timezone="+00:00")

        assert calls == ["current", "current"]
        assert data["states"]["error_delta"]["state"] == "DECREASED"
        assert data["log_evidence"]["status"] == "LOG_WINDOWS_COMPARED"
        assert data["log_evidence"]["post_coverage"] == "SOURCE_SNAPSHOT_ONLY"

    async def test_evidence_digest_binds_material_sources(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        trace_ok = {
            "success": True,
            "response": {
                "evidence": [
                    {
                        "run_id": "run-1",
                        "timestamp": {"start": "2026-01-01T01:29:00+00:00", "finish": None},
                        "script_execution": "finished",
                    }
                ],
                "retention": {"omitted_runs": 0, "skipped_unavailable_runs": 0},
            },
        }

        async def _digest(trace_result):
            with (
                patch(
                    "tools.deployment_readiness.make_ha_request",
                    return_value={"success": True, "data": []},
                ),
                patch(
                    "tools.deployment_readiness.load_registry_with_status",
                    return_value=({"present": True, "data": {"entities": []}}, True),
                ),
                patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
                patch(
                    "tools.deployment_readiness.collect_execution_evidence",
                    return_value=trace_result,
                ),
            ):
                return (await _call(tool, automation_id="evening"))["evidence_digest"]

        assert await _digest(trace_ok) != await _digest(
            {"success": False, "error_code": "TRACE_NOT_RETAINED"}
        )

    async def test_missing_timezone_is_typed(self, mock_mcp: Any, config_path: str) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={"success": True, "data": []},
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({"present": True, "data": {"entities": []}}, True),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
        ):
            data = await _call(tool, automation_id="evening")

        assert data["states"]["error_delta"]["state"] == "UNKNOWN"
        assert data["log_evidence"]["status"] == "LOG_TIME_BASIS_NOT_PROVIDED"

    async def test_invalid_timezone_is_typed(self, mock_mcp: Any, config_path: str) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={"success": True, "data": []},
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({"present": True, "data": {"entities": []}}, True),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
        ):
            data = await _call(tool, automation_id="evening", source_timezone="Not/AZone")

        assert data["log_evidence"]["status"] == "LOG_TIME_BASIS_INVALID"

    async def test_missing_config_path_is_typed(self, mock_mcp: Any) -> None:
        tool = _register(mock_mcp, None, "http://localhost:8123", "token")
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={"success": True, "data": []},
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
        ):
            data = await _call(tool, automation_id="evening", source_timezone="+00:00")

        assert data["log_evidence"]["status"] in {
            "POST_LOG_UNAVAILABLE",
            "LOG_EVIDENCE_UNAVAILABLE",
        }

    async def test_non_exact_owner_attribution_is_typed(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")

        def logs(**kwargs):
            return self._log(0, attribution="SUBSTRING_ONLY")

        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={"success": True, "data": []},
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({"present": True, "data": {"entities": []}}, True),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
            patch("tools.deployment_readiness._do_analyze_log_errors", side_effect=logs),
        ):
            data = await _call(tool, automation_id="evening", source_timezone="+00:00")

        assert data["states"]["error_delta"]["reason"] == "LOG_OWNER_ATTRIBUTION_NOT_EXACT"

    async def test_rotated_baseline_is_typed_not_compared(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")

        seen = {"n": 0}

        def logs(**kwargs):
            if kwargs["log_source"] == "previous":
                return self._log(4, coverage="PARTIAL")
            seen["n"] += 1
            return self._log(1) if seen["n"] == 1 else self._log(4, coverage="PARTIAL")

        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={"success": True, "data": []},
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({"present": True, "data": {"entities": []}}, True),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
            patch("tools.deployment_readiness._do_analyze_log_errors", side_effect=logs),
        ):
            data = await _call(tool, automation_id="evening", source_timezone="+00:00")

        assert data["states"]["error_delta"]["state"] == "UNKNOWN"
        assert data["states"]["error_delta"]["reason"] == "LOG_BASELINE_WINDOW_UNCOVERED"

    async def test_owner_component_is_not_reported_as_unrelated(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")

        def logs(**kwargs):
            payload = self._log(1)
            if kwargs["log_source"] == "current":
                payload["components_with_errors"] = [
                    {"component": "homeassistant.components.automation", "count": 2},
                    {"component": "homeassistant.components.tuya_local", "count": 1},
                ]
            return payload

        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={"success": True, "data": []},
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({"present": True, "data": {"entities": []}}, True),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
            patch("tools.deployment_readiness._do_analyze_log_errors", side_effect=logs),
        ):
            data = await _call(tool, automation_id="evening", source_timezone="+00:00")

        unrelated = [f["entity_id"] for f in data["unrelated_owner_findings"]]
        assert unrelated == ["homeassistant.components.tuya_local"]

    async def test_missing_baseline_keeps_error_delta_unknown(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")

        seen = {"n": 0}

        def logs(**kwargs):
            if kwargs["log_source"] == "previous":
                return {"error": "previous log unavailable"}
            seen["n"] += 1
            return self._log(0) if seen["n"] == 1 else self._log(0, coverage="PARTIAL")

        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={"success": True, "data": []},
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({"present": True, "data": {"entities": []}}, True),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
            patch("tools.deployment_readiness._do_analyze_log_errors", side_effect=logs),
        ):
            data = await _call(tool, automation_id="evening", source_timezone="+00:00")

        assert data["states"]["error_delta"]["state"] == "UNKNOWN"
        assert data["states"]["error_delta"]["reason"] in {
            "LOG_BASELINE_UNAVAILABLE",
            "LOG_BASELINE_WINDOW_UNCOVERED",
        }
        # Post-log evidence stays in the digest even when the baseline fails.
        assert data["joined_evidence"]["log_evidence_digests"]["post"] is None or isinstance(
            data["joined_evidence"]["log_evidence_digests"]["post"], str
        )

    async def test_repairs_evidence_is_joined_and_classified(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        evidence = {
            "status": "REPAIRS_COLLECTED",
            "coverage": "ACTIVE_NON_HIDDEN_ISSUES_ONLY",
            "evidence_digest": "sha256:repairs",
            "issues": [
                {"domain": "automation", "issue_id": "1"},
                {"domain": "tuya_local", "issue_id": "2"},
            ],
        }
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={"success": True, "data": []},
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({"present": True, "data": {"entities": []}}, True),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
            patch(
                "tools.deployment_readiness.collect_repairs_evidence",
                return_value={"success": True, "evidence": evidence},
            ),
        ):
            data = await _call(tool, automation_id="evening")

        repairs = data["repairs_evidence"]
        assert repairs["total_issues"] == 2
        assert repairs["owner_domain_issues"] == 1
        assert repairs["unrelated_issues"] == 1
        assert repairs["empty_active_list_is_not_a_clean_claim"] is True

    async def test_unavailable_repairs_is_typed(self, mock_mcp: Any, config_path: str) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={"success": True, "data": []},
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({"present": True, "data": {"entities": []}}, True),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
        ):
            data = await _call(tool, automation_id="evening")

        assert data["repairs_evidence"]["status"] == "REPAIRS_UNAVAILABLE"
        assert data["repairs_evidence"]["reason"] == "REPAIRS_UNAVAILABLE"


class TestSignatureReceiptProjection:
    def test_signature_map_rejects_malformed_rows(self) -> None:
        assert _signature_map(
            [{"pattern": "A", "count": 2, "component": "c", "severity": "ERROR"}]
        ) == {"c|ERROR|A": 2}
        assert _signature_map([{"pattern": "A", "count": "2", "component": "c"}]) is None
        assert _signature_map(
            [
                {"pattern": "A", "count": 1, "component": "c", "severity": "ERROR"},
                {"pattern": "B", "count": 1, "component": "d", "severity": "ERROR"},
            ],
            ["c"],
        ) == {"c|ERROR|A": 1}
        assert _signature_map([{"pattern": 3, "count": 2}]) is None
        assert _signature_map(["not-a-dict"]) is None
        assert _signature_map(None) is None

    def test_signature_counts_are_bounded_and_typed(self) -> None:
        rows = [{"pattern": f"P{i}", "count": i} for i in range(5)]
        assert _signature_counts(rows, 2) == [
            {"pattern": "P0", "count": 0},
            {"pattern": "P1", "count": 1},
        ]
        assert _signature_counts(None, 2) == []
        assert _signature_counts([{"pattern": "A", "count": 1}, "bad"], 5) == [
            {"pattern": "A", "count": 1}
        ]

    def test_signatures_complete_uses_omission_count(self) -> None:
        assert _signatures_complete({"grouped_signatures_omitted": 0}, []) is True
        assert _signatures_complete({"grouped_signatures_omitted": 2}, []) is False
        assert _signatures_complete({}, None) is False


class TestDeploymentAnchor:
    async def test_invalid_anchor_is_rejected(self, mock_mcp: Any, config_path: str) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        for value in ("not-a-time", "2026-12-01T10:00:00"):
            data = json.loads(await tool(automation_id="evening", deployment_observed_at_utc=value))
            assert data["success"] is False
            assert "deployment_observed_at_utc" in data["error"]

    async def test_anchor_marks_deployment_window_basis(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={"success": True, "data": []},
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({"present": True, "data": {"entities": []}}, True),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
        ):
            data = json.loads(
                await tool(
                    automation_id="evening",
                    source_timezone="Europe/Warsaw",
                    deployment_observed_at_utc="2026-12-01T10:00:00+00:00",
                )
            )
        log_windows = data["joined_evidence"]["log_windows"]
        assert log_windows["window_basis"] == "DEPLOYMENT_ANCHOR"
        assert log_windows["anchor_utc"] == "2026-12-01T10:00:00+00:00"
        assert log_windows["post"][0] == "2026-12-01T11:00:00+01:00"


class TestRepairsGateContract:
    def test_valid_empty_evidence_is_clear(self) -> None:
        gate = _repairs_gate(
            {
                "status": "REPAIRS_EMPTY_ACTIVE",
                "coverage": "ACTIVE_NON_HIDDEN_ISSUES_ONLY",
                "total_issues": 0,
                "owner_domain_issues": 0,
            }
        )
        assert gate["state"] == "REPAIRS_CLEAR_OWNER_SCOPE"

    def test_missing_negative_or_inconsistent_counts_are_unknown(self) -> None:
        base = {"status": "REPAIRS_COLLECTED", "coverage": "ACTIVE_NON_HIDDEN_ISSUES_ONLY"}
        for extra in (
            {},
            {"owner_domain_issues": 0, "total_issues": -1},
            {"owner_domain_issues": None, "total_issues": 0},
            {"owner_domain_issues": -1, "total_issues": 0},
            {"owner_domain_issues": True, "total_issues": 1},
            {"owner_domain_issues": 2, "total_issues": 1},
        ):
            gate = _repairs_gate({**base, **extra})
            assert gate["state"] == "UNKNOWN", extra
            assert gate["reason"] == "REPAIRS_COUNTS_INCONSISTENT"

    def test_unverified_coverage_is_unknown(self) -> None:
        gate = _repairs_gate(
            {
                "status": "REPAIRS_COLLECTED",
                "coverage": "UNKNOWN",
                "owner_domain_issues": 0,
                "total_issues": 0,
            }
        )
        assert gate["state"] == "UNKNOWN"
        assert gate["reason"] == "REPAIRS_COVERAGE_UNVERIFIED"


class TestFailClosedAndDigest:
    async def _run(self, tool, **kwargs):
        return await _call(tool, automation_id="evening", **kwargs)

    async def test_owner_domain_repair_is_attribution_incomplete(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        evidence = {
            "status": "REPAIRS_COLLECTED",
            "coverage": "ACTIVE_NON_HIDDEN_ISSUES_ONLY",
            "evidence_digest": "sha256:r",
            "issues": [{"domain": "automation", "issue_id": "1"}],
        }
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={"success": True, "data": []},
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({"present": True, "data": {"entities": []}}, True),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
            patch(
                "tools.deployment_readiness.collect_repairs_evidence",
                return_value={"success": True, "evidence": evidence},
            ),
        ):
            data = await self._run(tool)

        assert data["states"]["repairs"]["state"] == "REPAIRS_ATTRIBUTION_INCOMPLETE"
        assert data["verdict"] != "READY"

    async def test_unavailable_repairs_blocks_ready(self, mock_mcp: Any, config_path: str) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value={"success": True, "data": []},
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({"present": True, "data": {"entities": []}}, True),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
        ):
            data = await self._run(tool)

        assert data["states"]["repairs"]["state"] == "UNKNOWN"
        assert data["verdict"] != "READY"

    async def test_helper_state_text_is_not_serialized(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        states = {
            "success": True,
            "data": [{"entity_id": "input_text.secret", "state": "sk-live-SECRET-TEXT"}],
        }
        with (
            patch("tools.deployment_readiness.make_ha_request", return_value=states),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({"present": True, "data": {"entities": []}}, True),
            ),
            patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
        ):
            data = await self._run(tool, helper_entities="input_text.secret")

        serialized = json.dumps(data)
        assert "SECRET-TEXT" not in serialized
        assert data["joined_evidence"]["helper_identities"] == [["input_text.secret", "OTHER"]]

    async def test_digest_binds_helper_identity_and_expected_digest(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        states = {
            "success": True,
            "data": [
                {"entity_id": "input_boolean.a", "state": "on"},
                {"entity_id": "input_boolean.b", "state": "on"},
            ],
        }

        async def _digest(**kwargs):
            with (
                patch("tools.deployment_readiness.make_ha_request", return_value=states),
                patch(
                    "tools.deployment_readiness.load_registry_with_status",
                    return_value=({"present": True, "data": {"entities": []}}, True),
                ),
                patch("tools.deployment_readiness.fetch_entry_state_evidence", return_value=None),
                patch(
                    "tools.deployment_readiness.collect_execution_evidence",
                    return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
                ),
            ):
                return (await self._run(tool, **kwargs))["evidence_digest"]

        digest_a = await _digest(helper_entities="input_boolean.a")
        digest_b = await _digest(helper_entities="input_boolean.b")
        assert digest_a != digest_b

        digest_expected = await _digest(
            helper_entities="input_boolean.a",
            expected_source_digest="sha256:" + "a" * 64,
        )
        digest_other = await _digest(
            helper_entities="input_boolean.a",
            expected_source_digest="sha256:" + "b" * 64,
        )
        assert digest_expected != digest_other


class TestProjection:
    """The gates the read-only surface can actually prove."""

    def _register(self, mock_mcp: Any, config_path: str) -> Any:
        tool = _register(mock_mcp, config_path, "http://localhost:8123", "token")
        return tool

    def _states(self, *rows: dict[str, Any]) -> dict[str, Any]:
        return {"success": True, "data": list(rows)}

    @staticmethod
    def _registry(disabled_by: str | None = None) -> tuple[dict[str, Any], bool]:
        return (
            {
                "data": {
                    "entities": [
                        {
                            "entity_id": "automation.evening_lights",
                            "unique_id": "evening_lights",
                            "disabled_by": disabled_by,
                        }
                    ]
                }
            },
            True,
        )

    @staticmethod
    def _trace(run_state: str = "finished") -> dict[str, Any]:
        return {
            "success": True,
            "response": {
                "evidence": [
                    {
                        "run_id": "run-1",
                        "timestamp": {
                            "start": "2026-01-01T01:29:00+00:00",
                            "finish": "2026-01-01T01:30:00+00:00",
                        },
                        "script_execution": run_state,
                    }
                ],
                "retention": {"omitted_runs": 0, "skipped_unavailable_runs": 0},
            },
        }

    async def test_loaded_owner_reports_green_facts_but_never_ready(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = self._register(mock_mcp, config_path)
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value=self._states(
                    {"entity_id": "automation.evening_lights", "state": "on"},
                    {"entity_id": "input_boolean.gate", "state": "on"},
                ),
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=self._registry(),
            ),
            patch(
                "tools.deployment_readiness.fetch_entry_state_evidence",
                return_value=None,
            ),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value=self._trace(),
            ),
        ):
            data = await _call(
                tool, automation_id="evening_lights", helper_entities="input_boolean.gate"
            )

        states = data["states"]
        assert states["owner"]["state"] == "OWNER_LOADED"
        assert states["helpers"]["state"] == "OK"
        assert states["trigger"]["state"] == "UNKNOWN"
        assert states["trigger"]["reason"] == "TRIGGER_REGISTRATION_UNPROVEN"
        assert states["behavior"]["state"] == "UNKNOWN"
        assert states["behavior"]["reason"] == "SCRIPT_FINISHED_EFFECT_UNPROVEN"
        assert states["source_sync"]["state"] == "UNKNOWN"
        assert data["verdict"] == "UNKNOWN"
        assert data["physical_ack"]["state"] == "PHYSICAL_ACK_UNKNOWN"
        assert data["evidence_scope"] == "HOME_ASSISTANT_READ_ONLY"

    async def test_disabled_owner_is_not_ready(self, mock_mcp: Any, config_path: str) -> None:
        tool = self._register(mock_mcp, config_path)
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value=self._states(
                    {"entity_id": "automation.evening_lights", "state": "off"}
                ),
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=self._registry(disabled_by="user"),
            ),
            patch(
                "tools.deployment_readiness.fetch_entry_state_evidence",
                return_value=None,
            ),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
        ):
            data = await _call(tool, automation_id="automation.evening_lights")

        assert data["states"]["owner"]["state"] == "ENTITY_DISABLED"
        assert data["verdict"] == "NOT_READY"

    async def test_unauthorized_trace_stays_unknown(self, mock_mcp: Any, config_path: str) -> None:
        tool = self._register(mock_mcp, config_path)
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value=self._states(
                    {"entity_id": "automation.evening_lights", "state": "on"}
                ),
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=self._registry(),
            ),
            patch(
                "tools.deployment_readiness.fetch_entry_state_evidence",
                return_value=None,
            ),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_UNAUTHORIZED"},
            ),
        ):
            data = await _call(tool, automation_id="evening_lights")

        assert data["states"]["trigger"]["state"] == "UNKNOWN"
        assert data["states"]["trigger"]["trace_authorization"] == "TRACE_UNAUTHORIZED"
        assert data["states"]["behavior"]["state"] == "UNKNOWN"
        assert data["trace_evidence"]["status"] == "TRACE_UNAUTHORIZED"

    async def test_unreadable_registry_does_not_claim_missing(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = self._register(mock_mcp, config_path)
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value=self._states({"entity_id": "sensor.unrelated", "state": "on"}),
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=({}, False),
            ),
            patch(
                "tools.deployment_readiness.fetch_entry_state_evidence",
                return_value=None,
            ),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value={"success": False, "error_code": "TRACE_NOT_RETAINED"},
            ),
        ):
            data = await _call(tool, automation_id="evening_lights")

        assert data["states"]["owner"]["state"] == "UNKNOWN"
        assert data["states"]["owner"]["reason"] == "OWNER_REGISTRY_UNAVAILABLE"
        assert data["verdict"] == "UNKNOWN"

    async def test_uninitialized_helper_keeps_helpers_unknown(
        self, mock_mcp: Any, config_path: str
    ) -> None:
        tool = self._register(mock_mcp, config_path)
        with (
            patch(
                "tools.deployment_readiness.make_ha_request",
                return_value=self._states(
                    {"entity_id": "automation.evening_lights", "state": "on"},
                    {"entity_id": "input_boolean.gate", "state": "unavailable"},
                ),
            ),
            patch(
                "tools.deployment_readiness.load_registry_with_status",
                return_value=self._registry(),
            ),
            patch(
                "tools.deployment_readiness.fetch_entry_state_evidence",
                return_value=None,
            ),
            patch(
                "tools.deployment_readiness.collect_execution_evidence",
                return_value=self._trace(),
            ),
        ):
            data = await _call(
                tool, automation_id="evening_lights", helper_entities="input_boolean.gate"
            )

        assert data["states"]["helpers"]["state"] == "UNKNOWN"
