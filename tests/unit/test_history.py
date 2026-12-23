"""
Tests for tools/history.py
"""

import inspect
import json
import urllib.parse
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from tools.history import register_history_tools


@pytest.fixture(autouse=True)
def _isolate_logbook_collectors(monkeypatch):
    """Unit tests must never touch a real Logbook collector (AGENTS.md unit I/O rule)."""
    monkeypatch.setattr(
        "tools.logbook_evidence.collect_logbook_entity_events",
        lambda *a, **k: {"success": False, "error_code": "CONFIG_ERROR"},
    )
    monkeypatch.setattr(
        "tools.logbook_evidence.collect_logbook_context_events",
        lambda *a, **k: {"success": False, "error_code": "CONFIG_ERROR"},
    )
    yield


def _history_and_states(history_data, current_states=None, state_failures=()):
    """make_ha_request side effect answering history and per-entity state reads."""

    def request(_url, _token, endpoint, **_kwargs):
        if endpoint.startswith("/api/states/"):
            entity_id = endpoint.rsplit("/", 1)[1]
            if entity_id in state_failures:
                return {
                    "success": False,
                    "error": "entity state unavailable",
                    "error_code": "HTTP_ERROR",
                    "retryable": False,
                }
            payload = (current_states or {}).get(entity_id)
            if payload is None:
                return {
                    "success": False,
                    "error": "entity not found",
                    "error_code": "HTTP_ERROR",
                    "retryable": False,
                }
            return {"success": True, "data": payload}
        return {"success": True, "data": history_data}

    return request


class TestGetEntityStateHistorySummary:
    """Tests for get_entity_state_history_summary()."""

    @pytest.fixture(autouse=True)
    def history_setup(self, mock_mcp, ha_url, ha_token):
        self.mock_mcp = mock_mcp
        self.ha_url = ha_url
        self.ha_token = ha_token

        # Sample history data: 3 changes over 3 hours
        now = datetime.now(UTC)
        self.sample_history = [
            [
                {
                    "entity_id": "switch.test",
                    "state": "off",
                    "last_changed": (now - timedelta(hours=3)).isoformat(),
                },
                {
                    "entity_id": "switch.test",
                    "state": "on",
                    "last_changed": (now - timedelta(hours=2)).isoformat(),
                },
                {
                    "entity_id": "switch.test",
                    "state": "off",
                    "last_changed": (now - timedelta(hours=1)).isoformat(),
                },
            ]
        ]

    @pytest.mark.asyncio
    async def test_history_summary(self):
        """Test history summary calculation."""
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": self.sample_history}

            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)

            result = await self.mock_mcp._tools["get_entity_state_history_summary"](
                "switch.test", 24
            )

        data = json.loads(result)

        assert data["success"] is True
        assert data["entity_id"] == "switch.test"
        assert data["total_changes"] == 3

        # Check breakdown
        breakdown = data["states_breakdown"]
        assert "on" in breakdown
        assert "off" in breakdown
        assert breakdown["on"]["count"] == 1
        assert breakdown["off"]["count"] == 2

        # Check anomalies
        assert len(data["anomalies"]) == 0

    @pytest.mark.asyncio
    async def test_rapid_cycling_anomaly(self):
        """Test detection of rapid cycling."""
        now = datetime.now(UTC)
        rapid_history = [
            [
                {
                    "state": "on",
                    "last_changed": (now - timedelta(minutes=5)).isoformat(),
                },
                {
                    "state": "off",
                    "last_changed": (now - timedelta(minutes=4, seconds=50)).isoformat(),
                },
                {
                    "state": "on",
                    "last_changed": (now - timedelta(minutes=4, seconds=40)).isoformat(),
                },
                {
                    "state": "off",
                    "last_changed": (now - timedelta(minutes=4, seconds=30)).isoformat(),
                },
            ]
        ]

        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": rapid_history}

            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)

            result = await self.mock_mcp._tools["get_entity_state_history_summary"](
                "switch.test", 24
            )

        data = json.loads(result)
        assert len(data["anomalies"]) > 0
        assert "Rapid cycling" in data["anomalies"][0]

    @pytest.mark.asyncio
    async def test_history_api_error(self):
        """API failure → success: False."""
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": False, "error": "timeout"}
            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
            result = await self.mock_mcp._tools["get_entity_state_history_summary"](
                "switch.test", 24
            )
        data = json.loads(result)
        assert data["success"] is False
        assert "error" in data

    @pytest.mark.asyncio
    async def test_history_empty(self):
        """Empty history data → 'No history found' message."""
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": [[]]}
            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
            result = await self.mock_mcp._tools["get_entity_state_history_summary"](
                "switch.test", 24
            )
        data = json.loads(result)
        assert data["success"] is True
        assert "No history" in data.get("message", "")
        assert data["recorder_coverage"]["status"] == "UNVERIFIED"

    @pytest.mark.asyncio
    async def test_unavailable_states_retained(self):
        """Recorder failures must remain visible, with explicit unverified coverage."""
        now = datetime.now(UTC)
        history_with_noise = [
            [
                {
                    "state": "unavailable",
                    "last_changed": (now - timedelta(hours=3)).isoformat(),
                },
                {"state": "on", "last_changed": (now - timedelta(hours=2)).isoformat()},
                {
                    "state": "unknown",
                    "last_changed": (now - timedelta(hours=1)).isoformat(),
                },
            ]
        ]
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": history_with_noise}
            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
            result = await self.mock_mcp._tools["get_entity_state_history_summary"](
                "switch.test", 24
            )
        data = json.loads(result)
        assert data["success"] is True
        assert "unavailable" in data["states_breakdown"]
        assert "unknown" in data["states_breakdown"]
        assert "on" in data["states_breakdown"]
        assert data["total_changes"] == 3
        assert data["recorder_coverage"]["status"] == "UNVERIFIED"
        assert data["recorder_coverage"]["unknown_unavailable_retained"] is True

    @pytest.mark.asyncio
    async def test_hour_grouping_keeps_legacy_keys_and_exposes_utc(self):
        from datetime import timezone

        sample = (datetime.now(UTC) - timedelta(days=1)).replace(hour=12, minute=5)
        source_time = sample.astimezone(timezone(timedelta(hours=2)))
        rows = [[{"state": "21", "last_changed": source_time.isoformat()}]]
        with patch("tools.history.make_ha_request", return_value={"success": True, "data": rows}):
            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
            result = await self.mock_mcp._tools["get_entity_state_history_summary"](
                "sensor.temperature", 48, "hour"
            )

        data = json.loads(result)
        day = sample.date().isoformat()
        assert data["grouped"][f"{day}T14:00"]["avg"] == 21.0
        assert data["grouped_utc"][f"{day}T12:00Z"]["avg"] == 21.0

    @pytest.mark.asyncio
    async def test_out_of_order_duplicates_are_normalized_before_duration_math(self):
        now = datetime.now(UTC).replace(microsecond=0)
        rows = [
            [
                {"state": "on", "last_changed": (now - timedelta(minutes=2)).isoformat()},
                {"state": "off", "last_changed": (now - timedelta(minutes=5)).isoformat()},
                {"state": "off", "last_changed": (now - timedelta(minutes=5)).isoformat()},
            ]
        ]
        with patch("tools.history.make_ha_request", return_value={"success": True, "data": rows}):
            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
            result = await self.mock_mcp._tools["get_entity_state_history_summary"](
                "switch.test", 1
            )

        data = json.loads(result)
        assert data["total_changes"] == 2
        assert data["states_breakdown"]["off"]["total_duration_min"] == 3.0
        assert data["states_breakdown"]["on"]["total_duration_min"] == 2.0
        assert data["recorder_coverage"]["duplicate_rows"] == 1
        assert (
            data["recorder_coverage"]["observed_start_utc"]
            == (now - timedelta(minutes=5)).isoformat()
        )

    @pytest.mark.asyncio
    async def test_missing_state_is_not_observed_unknown(self):
        now = datetime.now(UTC)
        rows = [
            {"state": "unknown", "last_changed": (now - timedelta(minutes=10)).isoformat()},
            {"last_changed": (now - timedelta(minutes=5)).isoformat()},
        ]
        with patch("tools.history.make_ha_request", return_value={"success": True, "data": [rows]}):
            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
            result = await self.mock_mcp._tools["get_entity_state_history_summary"](
                "switch.test", 1
            )

        data = json.loads(result)
        assert data["states_breakdown"]["unknown"]["count"] == 1
        assert data["states_breakdown"]["unknown"]["total_duration_min"] == 5.0
        assert data["recorder_coverage"]["missing_state_rows"] == 1
        assert data["current_state_duration_min"] == 0

    @pytest.mark.asyncio
    async def test_missing_timestamp_never_proves_completeness(self):
        now = datetime.now(UTC)
        rows = [
            [
                {"state": "on", "last_changed": (now - timedelta(minutes=5)).isoformat()},
                {"state": "unavailable", "last_changed": "not-a-date"},
            ]
        ]
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": rows}
            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
            result = await self.mock_mcp._tools["get_entity_state_history_summary"](
                "switch.test", 24
            )
        data = json.loads(result)
        assert data["success"] is True
        assert data["recorder_coverage"]["invalid_timestamps"] == 1
        assert data["recorder_coverage"]["status"] == "UNVERIFIED"

    @pytest.mark.asyncio
    async def test_pre_window_duration_is_clamped(self):
        now = datetime.now(UTC)
        rows = [
            [
                {"state": "on", "last_changed": (now - timedelta(hours=48)).isoformat()},
                {"state": "off", "last_changed": (now - timedelta(hours=1)).isoformat()},
            ]
        ]
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": rows}
            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
            result = await self.mock_mcp._tools["get_entity_state_history_summary"](
                "switch.test", 24
            )
        data = json.loads(result)
        assert data["success"] is True
        assert 22.9 * 60 <= data["states_breakdown"]["on"]["total_duration_min"] <= 23.1 * 60
        assert data["recorder_coverage"]["status"] == "UNVERIFIED"

    @pytest.mark.asyncio
    async def test_high_cardinality_state_breakdown_is_bounded(self):
        now = datetime.now(UTC)
        rows = [
            [
                {"state": str(i), "last_changed": (now - timedelta(minutes=80 - i)).isoformat()}
                for i in range(80)
            ]
        ]
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": rows}
            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
            result = await self.mock_mcp._tools["get_entity_state_history_summary"](
                "sensor.test", 24
            )
        data = json.loads(result)
        assert data["success"] is True
        assert len(data["states_breakdown"]) == 32
        assert data["recorder_coverage"]["state_breakdown_truncated"] is True
        assert data["recorder_coverage"]["omitted_state_labels"] == 48

    @pytest.mark.asyncio
    async def test_unavailable_survives_high_cardinality_truncation(self):
        now = datetime.now(UTC)
        rows = [
            [
                {
                    "state": str(i),
                    "last_changed": (now - timedelta(minutes=81 - i)).isoformat(),
                }
                for i in range(80)
            ]
            + [{"state": "unavailable", "last_changed": now.isoformat()}]
        ]
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": rows}
            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
            result = await self.mock_mcp._tools["get_entity_state_history_summary"](
                "sensor.test", 24
            )
        data = json.loads(result)
        assert data["success"] is True
        assert len(data["states_breakdown"]) == 32
        assert "unavailable" in data["states_breakdown"]
        assert data["recorder_coverage"]["omitted_state_labels"] == 49

    @pytest.mark.asyncio
    async def test_detail_level_full_default_backward_compat(self):
        """detail_level='full' (default) uses minimal_response=false in the API call."""
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": [[]]}
            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
            await self.mock_mcp._tools["get_entity_state_history_summary"]("switch.test", 24)

        called_url = mock_request.call_args[0][2]
        assert "minimal_response=false" in called_url
        assert "end_time=" in called_url

    @pytest.mark.asyncio
    async def test_detail_level_summary_uses_minimal_response(self):
        """detail_level='summary' uses minimal_response=true in the API call."""
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": [[]]}
            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
            await self.mock_mcp._tools["get_entity_state_history_summary"](
                "switch.test", 24, None, "summary"
            )

        called_url = mock_request.call_args[0][2]
        assert "minimal_response=true" in called_url

    @pytest.mark.asyncio
    async def test_detail_level_invalid_returns_error(self):
        """Invalid detail_level returns error response."""
        register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
        result = await self.mock_mcp._tools["get_entity_state_history_summary"](
            "switch.test", 24, None, "minimal"
        )
        data = json.loads(result)
        assert data["success"] is False
        assert "Invalid detail_level" in data.get("error", "")

    @pytest.mark.asyncio
    async def test_compact_true_forces_minimal_response(self):
        """compact=True forces minimal_response=true in the API call."""
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": [[]]}
            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
            await self.mock_mcp._tools["get_entity_state_history_summary"](
                "switch.test", 24, None, "full", True
            )

        called_url = mock_request.call_args[0][2]
        assert "minimal_response=true" in called_url

    @pytest.mark.asyncio
    async def test_compact_false_default_backward_compat(self):
        """compact=False (default) uses minimal_response=false (with detail_level='full')."""
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": [[]]}
            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
            await self.mock_mcp._tools["get_entity_state_history_summary"]("switch.test", 24)

        called_url = mock_request.call_args[0][2]
        assert "minimal_response=false" in called_url


class TestGetRecentStateChanges:
    """Tests for get_recent_state_changes()."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, ha_url, ha_token):
        self.mock_mcp = mock_mcp
        self.ha_url = ha_url
        self.ha_token = ha_token

        now = datetime.now(UTC)
        self.sample_history = [
            # Entity 1 history
            [
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": (now - timedelta(minutes=5)).isoformat(),
                },
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": (now - timedelta(minutes=2)).isoformat(),
                },
            ],
            # Entity 2 history
            [
                {
                    "entity_id": "sensor.temp",
                    "state": "20",
                    "last_changed": (now - timedelta(minutes=8)).isoformat(),
                },
                {
                    "entity_id": "sensor.temp",
                    "state": "21",
                    "last_changed": (now - timedelta(minutes=1)).isoformat(),
                },
            ],
        ]

    @pytest.mark.asyncio
    async def test_recent_changes(self):
        """Test getting recent changes."""
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": self.sample_history}

            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)

            result = await self.mock_mcp._tools["get_recent_state_changes"](10)

        data = json.loads(result)

        assert data["success"] is True
        assert data["period_minutes"] == 10
        # 4 events total
        assert data["total_changes"] == 4

        # Check sorting (newest first)
        changes = data["changes"]
        assert changes[0]["entity_id"] == "sensor.temp"  # 1 min ago
        assert changes[1]["entity_id"] == "switch.one"  # 2 min ago

    @pytest.mark.asyncio
    async def test_recent_changes_filter_domain(self):
        """Test filtering recent changes by domain."""
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": self.sample_history}

            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)

            result = await self.mock_mcp._tools["get_recent_state_changes"](10, domains="switch")

        data = json.loads(result)

        assert data["success"] is True
        # Only switch.one events should remain
        assert data["total_changes"] == 2
        for change in data["changes"]:
            assert change["entity_id"].startswith("switch.")

    @pytest.mark.asyncio
    async def test_recent_changes_api_error(self):
        """API failure → success: False."""
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": False, "error": "timeout"}
            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
            result = await self.mock_mcp._tools["get_recent_state_changes"](10)
        data = json.loads(result)
        assert data["success"] is False
        assert "error" in data

    @pytest.mark.asyncio
    async def test_recent_changes_truncation(self):
        """More than 50 changes → truncated to 50 and 'note' field present."""
        now = datetime.now(UTC)
        # Build 60 change events for one entity
        many_history = [
            [
                {
                    "entity_id": "switch.flood",
                    "state": "on" if i % 2 == 0 else "off",
                    "last_changed": (now - timedelta(seconds=i * 10)).isoformat(),
                }
                for i in range(60)
            ]
        ]
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": many_history}
            register_history_tools(self.mock_mcp, self.ha_url, self.ha_token)
            result = await self.mock_mcp._tools["get_recent_state_changes"](60)
        data = json.loads(result)
        assert data["success"] is True
        assert len(data["changes"]) == 50
        assert "note" in data


class TestExactUtcTimeline:
    """Issue #53 exact-window and provenance contract."""

    def _history(self):
        return [
            [
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": "2025-12-31T23:50:00+00:00",
                },
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": "2026-01-01T00:30:00+00:00",
                },
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": "2026-01-01T01:30:00+00:00",
                },
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": "2026-01-01T03:00:00+00:00",
                },
            ]
        ]

    @pytest.mark.asyncio
    async def test_exact_window_reports_coverage_and_continuation(self, mock_mcp, ha_url, ha_token):
        register_history_tools(mock_mcp, ha_url, ha_token)
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.side_effect = _history_and_states(
                self._history(),
                current_states={
                    "switch.one": {
                        "entity_id": "switch.one",
                        "state": "off",
                        "last_changed": "2026-01-01T03:00:00+00:00",
                        "last_updated": "2026-01-01T03:00:00+00:00",
                        "last_reported": "2026-01-01T03:00:00+00:00",
                    }
                },
            )
            result = await mock_mcp._tools["get_recent_state_changes"](
                entity_ids="switch.one",
                start_utc="2026-01-01T00:00:00+00:00",
                end_utc="2026-01-01T02:00:00+00:00",
                limit=1,
            )
        data = json.loads(result)
        assert data["success"] is True
        assert data["total_changes"] == 2
        assert len(data["changes"]) == 1
        assert data["changes"][0]["utc_timestamp"] == "2026-01-01T01:30:00+00:00"
        assert data["changes"][0]["from_state"] == "on"
        assert data["covered_utc_window"]["start_utc"] == "2026-01-01T00:30:00+00:00"
        assert data["covered_utc_window"]["end_utc"] == "2026-01-01T01:30:00+00:00"
        assert data["covered_utc_window"]["completeness"] == "PARTIAL"
        assert data["covered_utc_window"]["retention_coverage"] == "COVERS_REQUESTED_WINDOW"
        assert data["covered_utc_window"]["earliest_sample_utc"] == "2025-12-31T23:50:00+00:00"
        assert data["covered_utc_window"]["current_state_status"] == "COMPLETE"
        assert data["covered_utc_window"]["registry_status"] == "NOT_VERIFIED"
        assert data["current_state"]["status"] == "COMPLETE"
        observation = data["current_state"]["entities"][0]
        assert observation["relation_to_window"] == "MATCHES_LAST_OBSERVED_IN_WINDOW"
        assert observation["registry"] is None
        assert data["event_classes"]["transient_events"] == "EVENT_BUS_NOT_PERSISTED"
        # No trace selection was requested, so the capability is not a failure.
        assert data["event_classes"]["automation_trace"] == "NOT_REQUESTED"
        assert data["continuation"]["truncated"] is True
        assert data["continuation"]["next_cursor"].startswith("v1.")
        assert data["continuation"]["offset"] == 0
        assert data["evidence_digest"].startswith("sha256:")
        assert data["recorder_qualification"]["backend_calls"] == {
            "rest_requests": 2,
            "collector_invocations": 1,
            "trace_invocations": 0,
            "logbook_invocations": 1,
        }
        called_url = mock_request.call_args_list[0][0][2]
        assert "filter_entity_id=switch.one" in called_url
        assert "end_time=2026-01-01T02%3A00%3A00%2B00%3A00" in called_url

    @pytest.mark.asyncio
    async def test_start_only_exact_window_defaults_end_to_now(self, mock_mcp, ha_url, ha_token):
        register_history_tools(mock_mcp, ha_url, ha_token)
        before = datetime.now(UTC)
        start = (before - timedelta(hours=1)).isoformat()
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": self._history()}
            result = await mock_mcp._tools["get_recent_state_changes"](
                entity_ids="switch.one",
                start_utc=start,
            )
        after = datetime.now(UTC)
        data = json.loads(result)
        assert data["success"] is True
        assert data["requested_utc_window"]["start_utc"] == start
        called_url = mock_request.call_args_list[0][0][2]
        query = urllib.parse.urlsplit(called_url).query
        params = urllib.parse.parse_qs(query, keep_blank_values=True)
        end_time = datetime.fromisoformat(params["end_time"][0])
        assert before <= end_time <= after

    @pytest.mark.asyncio
    async def test_naive_exact_boundary_fails_before_api(self, mock_mcp, ha_url, ha_token):
        register_history_tools(mock_mcp, ha_url, ha_token)
        with patch("tools.history.make_ha_request") as mock_request:
            result = await mock_mcp._tools["get_recent_state_changes"](
                start_utc="2026-01-01T00:00:00"
            )
        data = json.loads(result)
        assert data["success"] is False
        mock_request.assert_not_called()

    @pytest.mark.asyncio
    async def test_cursor_pages_equal_timestamps_without_gaps_or_duplicates(
        self, mock_mcp, ha_url, ha_token
    ):
        register_history_tools(mock_mcp, ha_url, ha_token)
        history = [
            [
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": "2025-12-31T23:50:00+00:00",
                },
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": "2026-01-01T00:30:00+00:00",
                },
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": "2026-01-01T00:30:00+00:00",
                },
            ],
            [
                {
                    "entity_id": "light.office",
                    "state": "off",
                    "last_changed": "2025-12-31T23:50:00+00:00",
                },
                {
                    "entity_id": "light.office",
                    "state": "on",
                    "last_changed": "2026-01-01T00:30:00+00:00",
                },
            ],
        ]
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": history}
            first = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one,light.office",
                    start_utc="2026-01-01T00:00:00+00:00",
                    end_utc="2026-01-01T02:00:00+00:00",
                    limit=2,
                )
            )
            cursor = first["continuation"]["next_cursor"]
            second = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](cursor=cursor, limit=2)
            )

        assert first["success"] is True
        assert second["success"] is True
        assert first["total_changes"] == second["total_changes"] == 3
        rows = first["changes"] + second["changes"]
        assert [(row["entity_id"], row["to_state"]) for row in rows] == [
            ("light.office", "on"),
            ("switch.one", "off"),
            ("switch.one", "on"),
        ]
        assert [row["sequence"] for row in rows] == [0, 1, 2]
        assert second["continuation"]["next_cursor"] is None

    @pytest.mark.asyncio
    async def test_cursor_rejects_mismatched_entity_selection(self, mock_mcp, ha_url, ha_token):
        register_history_tools(mock_mcp, ha_url, ha_token)
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": self._history()}
            first = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc="2026-01-01T00:00:00+00:00",
                    end_utc="2026-01-01T02:00:00+00:00",
                    limit=1,
                )
            )
            result = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="light.office", cursor=first["continuation"]["next_cursor"]
                )
            )

        assert result["success"] is False
        assert result["error"]["code"] == "MISMATCH"

    @pytest.mark.asyncio
    async def test_cursor_rejects_changed_evidence_generation(self, mock_mcp, ha_url, ha_token):
        register_history_tools(mock_mcp, ha_url, ha_token)
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": self._history()}
            first = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc="2026-01-01T00:00:00+00:00",
                    end_utc="2026-01-01T02:00:00+00:00",
                    limit=1,
                )
            )
            changed = self._history()
            changed[0][1]["state"] = "off"
            mock_request.return_value = {"success": True, "data": changed}
            result = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    cursor=first["continuation"]["next_cursor"]
                )
            )

        assert result["success"] is False
        assert result["error"]["code"] == "STALE"

    @pytest.mark.asyncio
    async def test_event_budget_rejects_oversized_source_before_normalization(
        self, mock_mcp, ha_url, ha_token
    ):
        register_history_tools(mock_mcp, ha_url, ha_token)
        rows = [
            {
                "entity_id": "light.office",
                "state": "on",
                "last_changed": "2026-01-01T00:30:00+00:00",
            }
            for _ in range(5001)
        ]
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.return_value = {"success": True, "data": [rows]}
            result = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="light.office",
                    start_utc="2026-01-01T00:00:00+00:00",
                    end_utc="2026-01-01T02:00:00+00:00",
                )
            )

        assert result["success"] is False
        assert "5000-event" in result["error"]

    @pytest.mark.asyncio
    async def test_backend_bounds_fail_before_request(self, mock_mcp, ha_url, ha_token):
        register_history_tools(mock_mcp, ha_url, ha_token)
        with patch("tools.history.make_ha_request") as mock_request:
            too_many = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids=",".join(f"light.room_{index}" for index in range(26))
                )
            )
            too_wide = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="light.office",
                    start_utc="2026-01-01T00:00:00+00:00",
                    end_utc="2026-01-03T00:00:00+00:00",
                )
            )

        assert too_many["success"] is False
        assert too_wide["success"] is False
        mock_request.assert_not_called()


class TestCurrentStateCorrelation:
    """Issue #53 current-state correlation and registry existence."""

    def _history(self):
        now = datetime.now(UTC)
        return [
            [
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": (now - timedelta(minutes=3)).isoformat(),
                },
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": (now - timedelta(minutes=1, seconds=30)).isoformat(),
                },
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": (now - timedelta(seconds=30)).isoformat(),
                },
            ]
        ]

    def _current_state(self, state, **overrides):
        now = datetime.now(UTC)
        row = {
            "entity_id": "switch.one",
            "state": state,
            "last_changed": now.isoformat(),
            "last_updated": now.isoformat(),
            "last_reported": now.isoformat(),
        }
        row.update(overrides)
        return row

    async def _run(
        self,
        mock_mcp,
        ha_url,
        ha_token,
        side_effect,
        config_path=None,
        entity_ids="switch.one",
        **kwargs,
    ):
        register_history_tools(mock_mcp, ha_url, ha_token, config_path=config_path)
        with patch("tools.history.make_ha_request", side_effect=side_effect):
            return json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids=entity_ids, minutes=2, **kwargs
                )
            )

    @pytest.mark.asyncio
    async def test_changed_after_window_is_reported(self, mock_mcp, ha_url, ha_token):
        now = datetime.now(UTC)
        window_end = now - timedelta(minutes=1)
        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(
                self._history(),
                current_states={"switch.one": self._current_state("idle")},
            ),
            start_utc=(now - timedelta(minutes=5)).isoformat(),
            end_utc=window_end.isoformat(),
        )

        assert data["current_state"]["status"] == "COMPLETE"
        observation = data["current_state"]["entities"][0]
        assert observation["observation"] == "OBSERVED"
        assert observation["relation_to_window"] == "CHANGED_AFTER_WINDOW"

    @pytest.mark.asyncio
    async def test_currently_unavailable_state_is_classified(self, mock_mcp, ha_url, ha_token):
        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(
                self._history(),
                current_states={"switch.one": self._current_state("unavailable")},
            ),
        )

        assert data["current_state"]["status"] == "COMPLETE"
        assert data["current_state"]["entities"][0]["relation_to_window"] == "CURRENTLY_UNAVAILABLE"

    @pytest.mark.asyncio
    async def test_state_fetch_failure_is_partial_and_counts_backend_calls(
        self, mock_mcp, ha_url, ha_token
    ):
        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(self._history(), state_failures=("switch.one",)),
        )

        assert data["covered_utc_window"]["current_state_status"] == "PARTIAL"
        assert data["current_state"]["status"] == "PARTIAL"
        observation = data["current_state"]["entities"][0]
        assert observation["observation"] == "CURRENT_STATE_UNAVAILABLE"
        assert observation["error_code"] == "HTTP_ERROR"
        assert data["recorder_qualification"]["backend_calls"] == {
            "rest_requests": 2,
            "collector_invocations": 1,
            "trace_invocations": 0,
            "logbook_invocations": 1,
        }

    @pytest.mark.asyncio
    async def test_continuation_page_skips_current_state(self, mock_mcp, ha_url, ha_token):
        register_history_tools(mock_mcp, ha_url, ha_token)
        with patch(
            "tools.history.make_ha_request", side_effect=_history_and_states(self._history())
        ):
            first = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one", minutes=2, limit=1
                )
            )
            second = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    minutes=2,
                    limit=1,
                    cursor=first["continuation"]["next_cursor"],
                )
            )

        assert second["covered_utc_window"]["current_state_status"] == "NOT_QUERIED"
        assert second["current_state"]["reason"] == "CONTINUATION_PAGE"
        assert second["current_state"]["entities"] == []
        assert second["covered_utc_window"]["registry_status"] == "NOT_QUERIED"
        assert second["recorder_qualification"]["backend_calls"] == {
            "rest_requests": 1,
            "collector_invocations": 0,
            "trace_invocations": 0,
            "logbook_invocations": 0,
        }

    @pytest.mark.asyncio
    async def test_unchanged_entity_matches_its_baseline(self, mock_mcp, ha_url, ha_token):
        now = datetime.now(UTC)
        baseline_only = [
            [
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": (now - timedelta(minutes=3)).isoformat(),
                }
            ]
        ]

        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(
                baseline_only,
                current_states={"switch.one": self._current_state("off")},
            ),
        )

        observation = data["current_state"]["entities"][0]
        assert observation["relation_to_window"] == "MATCHES_BASELINE_BEFORE_WINDOW"

    @pytest.mark.asyncio
    async def test_no_historical_state_is_explicit(self, mock_mcp, ha_url, ha_token):
        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(
                [],
                current_states={"switch.one": self._current_state("on")},
            ),
        )

        observation = data["current_state"]["entities"][0]
        assert observation["relation_to_window"] == "NO_HISTORICAL_STATE"

    @pytest.mark.asyncio
    async def test_retention_is_partial_when_the_first_sample_is_inside_the_window(
        self, mock_mcp, ha_url, ha_token
    ):
        register_history_tools(mock_mcp, ha_url, ha_token)
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.side_effect = _history_and_states(
                [
                    [
                        {
                            "entity_id": "switch.one",
                            "state": "on",
                            "last_changed": "2026-01-01T00:30:00+00:00",
                        }
                    ]
                ],
                current_states={},
            )
            result = await mock_mcp._tools["get_recent_state_changes"](
                entity_ids="switch.one",
                start_utc="2026-01-01T00:00:00+00:00",
                end_utc="2026-01-01T01:00:00+00:00",
            )

        data = json.loads(result)

        assert data["covered_utc_window"]["retention_coverage"] == "PARTIAL"
        assert data["covered_utc_window"]["earliest_sample_utc"] == "2026-01-01T00:30:00+00:00"

    @pytest.mark.asyncio
    async def test_malformed_live_state_row_is_not_an_observation(self, mock_mcp, ha_url, ha_token):
        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(
                self._history(),
                current_states={"switch.one": {"state": "on"}},
            ),
        )

        assert data["covered_utc_window"]["current_state_status"] == "PARTIAL"
        observation = data["current_state"]["entities"][0]
        assert observation["observation"] == "CURRENT_STATE_UNAVAILABLE"
        assert observation["reason"] == "MALFORMED_STATE_ROW"

    @pytest.mark.asyncio
    async def test_unparseable_last_changed_is_malformed(self, mock_mcp, ha_url, ha_token):
        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(
                self._history(),
                current_states={"switch.one": self._current_state("on", last_changed="not-a-time")},
            ),
        )

        assert data["current_state"]["status"] == "PARTIAL"
        observation = data["current_state"]["entities"][0]
        assert observation["observation"] == "CURRENT_STATE_UNAVAILABLE"
        assert observation["reason"] == "MALFORMED_STATE_ROW"

    @pytest.mark.asyncio
    async def test_misbound_live_state_row_is_not_an_observation(self, mock_mcp, ha_url, ha_token):
        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(
                self._history(),
                current_states={"switch.one": self._current_state("on", entity_id="switch.two")},
            ),
        )

        assert data["current_state"]["status"] == "PARTIAL"
        observation = data["current_state"]["entities"][0]
        assert observation["observation"] == "CURRENT_STATE_UNAVAILABLE"
        assert observation["reason"] == "MALFORMED_STATE_ROW"

    @pytest.mark.asyncio
    async def test_invalid_entity_id_skips_the_live_lookup(self, mock_mcp, ha_url, ha_token):
        endpoints: list[str] = []

        def request(_url, _token, endpoint, **_kwargs):
            endpoints.append(endpoint)
            if endpoint.startswith("/api/states/"):
                return {"success": True, "data": {"entity_id": "x", "state": "on"}}
            return {"success": True, "data": self._history()}

        register_history_tools(mock_mcp, ha_url, ha_token)
        with patch("tools.history.make_ha_request", side_effect=request):
            data = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](entity_ids="bad id", minutes=2)
            )

        observation = data["current_state"]["entities"][0]
        assert observation["observation"] == "INVALID_ENTITY_ID"
        assert observation["relation_to_window"] is None
        assert not any(endpoint.startswith("/api/states/") for endpoint in endpoints)
        assert data["recorder_qualification"]["backend_calls"] == {
            "rest_requests": 1,
            "collector_invocations": 1,
            "trace_invocations": 0,
            "logbook_invocations": 1,
        }

    @pytest.mark.asyncio
    async def test_non_object_live_payload_is_malformed(self, mock_mcp, ha_url, ha_token):
        def request(_url, _token, endpoint, **_kwargs):
            if endpoint.startswith("/api/states/"):
                return {"success": True, "data": []}
            return {"success": True, "data": self._history()}

        register_history_tools(mock_mcp, ha_url, ha_token)
        with patch("tools.history.make_ha_request", side_effect=request):
            data = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one", minutes=2
                )
            )

        assert data["current_state"]["status"] == "PARTIAL"
        observation = data["current_state"]["entities"][0]
        assert observation["observation"] == "CURRENT_STATE_UNAVAILABLE"
        assert observation["reason"] == "MALFORMED_STATE_ROW"

    @pytest.mark.asyncio
    async def test_split_groups_keep_the_latest_state(self, mock_mcp, ha_url, ha_token):
        history = [
            [
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": "2026-01-01T00:40:00+00:00",
                }
            ],
            [
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": "2026-01-01T00:20:00+00:00",
                }
            ],
        ]

        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(
                history,
                current_states={
                    "switch.one": self._current_state(
                        "on", last_changed="2026-01-01T00:45:00+00:00"
                    )
                },
            ),
            start_utc="2026-01-01T00:00:00+00:00",
            end_utc="2026-01-01T01:00:00+00:00",
        )

        observation = data["current_state"]["entities"][0]
        assert observation["relation_to_window"] == "MATCHES_LAST_OBSERVED_IN_WINDOW"
        assert data["covered_utc_window"]["last_observed_state"] == "on"
        assert data["covered_utc_window"]["last_observed_state_utc"] == "2026-01-01T00:40:00+00:00"

    @pytest.mark.asyncio
    async def test_equal_timestamp_last_state_follows_source_order(
        self, mock_mcp, ha_url, ha_token
    ):
        stamp = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
        history = [
            [
                {"entity_id": "switch.one", "state": "off", "last_changed": stamp},
                {"entity_id": "switch.one", "state": "on", "last_changed": stamp},
            ]
        ]

        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(
                history,
                current_states={"switch.one": self._current_state("on", last_changed=stamp)},
            ),
        )

        observation = data["current_state"]["entities"][0]
        assert observation["relation_to_window"] == "MATCHES_LAST_OBSERVED_IN_WINDOW"

    @pytest.mark.asyncio
    async def test_continuation_page_does_not_touch_the_registry(
        self, mock_mcp, ha_url, ha_token, tmp_path
    ):
        storage = tmp_path / ".storage"
        storage.mkdir()
        (storage / "core.entity_registry").write_text(
            '{"data": {"entities": [{"entity_id": "switch.one"}]}}', encoding="utf-8"
        )
        register_history_tools(mock_mcp, ha_url, ha_token, config_path=str(tmp_path))
        with patch(
            "tools.history.make_ha_request", side_effect=_history_and_states(self._history())
        ):
            first = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one", minutes=2, limit=1
                )
            )
            second = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    minutes=2,
                    limit=1,
                    cursor=first["continuation"]["next_cursor"],
                )
            )

        assert first["covered_utc_window"]["registry_status"] == "COMPLETE"
        assert second["covered_utc_window"]["registry_status"] == "NOT_QUERIED"

    @pytest.mark.asyncio
    async def test_domain_filter_applies_to_live_reads(self, mock_mcp, ha_url, ha_token):
        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(self._history()),
            domains="climate",
        )

        assert data["covered_utc_window"]["current_state_status"] == "NOT_QUERIED"
        assert data["current_state"]["reason"] == "EXCLUDED_BY_DOMAIN_FILTER"
        assert data["recorder_qualification"]["backend_calls"] == {
            "rest_requests": 1,
            "collector_invocations": 0,
            "trace_invocations": 0,
            "logbook_invocations": 0,
        }

    @pytest.mark.asyncio
    async def test_equal_timestamps_across_groups_follow_group_order(
        self, mock_mcp, ha_url, ha_token
    ):
        history = [
            [
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": "2026-01-01T00:30:00+00:00",
                }
            ],
            [
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": "2026-01-01T00:30:00+00:00",
                }
            ],
        ]

        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(
                history,
                current_states={
                    "switch.one": self._current_state(
                        "on", last_changed="2026-01-01T00:30:00+00:00"
                    )
                },
            ),
            start_utc="2026-01-01T00:00:00+00:00",
            end_utc="2026-01-01T01:00:00+00:00",
        )

        observation = data["current_state"]["entities"][0]
        assert observation["relation_to_window"] == "MATCHES_LAST_OBSERVED_IN_WINDOW"
        assert data["covered_utc_window"]["last_observed_state"] == "on"

    @pytest.mark.asyncio
    async def test_offset_timestamp_is_normalized_in_the_summary(self, mock_mcp, ha_url, ha_token):
        register_history_tools(mock_mcp, ha_url, ha_token)
        with patch("tools.history.make_ha_request") as mock_request:
            mock_request.side_effect = _history_and_states(
                [
                    [
                        {
                            "entity_id": "switch.one",
                            "state": "on",
                            "last_changed": "2026-01-01T02:40:00+02:00",
                        }
                    ]
                ],
                current_states={},
            )
            result = await mock_mcp._tools["get_recent_state_changes"](
                entity_ids="switch.one",
                start_utc="2026-01-01T00:00:00+00:00",
                end_utc="2026-01-01T01:00:00+00:00",
            )

        data = json.loads(result)

        assert data["covered_utc_window"]["last_observed_state"] == "on"
        assert data["covered_utc_window"]["last_observed_state_utc"] == "2026-01-01T00:40:00+00:00"

    @pytest.mark.asyncio
    async def test_split_baselines_keep_the_latest_pre_window_state(
        self, mock_mcp, ha_url, ha_token
    ):
        history = [
            [
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": "2025-12-31T23:59:00+00:00",
                }
            ],
            [
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": "2025-12-31T23:50:00+00:00",
                }
            ],
        ]

        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(
                history,
                current_states={"switch.one": self._current_state("on")},
            ),
            start_utc="2026-01-01T00:00:00+00:00",
            end_utc="2026-01-01T01:00:00+00:00",
        )

        observation = data["current_state"]["entities"][0]
        assert observation["relation_to_window"] == "MATCHES_BASELINE_BEFORE_WINDOW"

    @pytest.mark.asyncio
    async def test_distinct_entity_tie_keeps_ascending_entity_order(
        self, mock_mcp, ha_url, ha_token
    ):
        history = [
            [{"entity_id": "switch.b", "state": "y", "last_changed": "2026-01-01T00:30:00+00:00"}],
            [{"entity_id": "switch.a", "state": "x", "last_changed": "2026-01-01T00:30:00+00:00"}],
        ]

        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(
                history,
                current_states={
                    "switch.a": self._current_state("x", entity_id="switch.a"),
                    "switch.b": self._current_state("y", entity_id="switch.b"),
                },
            ),
            entity_ids="switch.a,switch.b",
            start_utc="2026-01-01T00:00:00+00:00",
            end_utc="2026-01-01T01:00:00+00:00",
        )

        assert data["covered_utc_window"]["last_observed_state"] == "x"

    @pytest.mark.asyncio
    async def test_retention_requires_coverage_for_every_selected_entity(
        self, mock_mcp, ha_url, ha_token
    ):
        history = [
            [
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": "2025-12-31T23:50:00+00:00",
                },
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": "2026-01-01T00:10:00+00:00",
                },
            ],
            [
                {
                    "entity_id": "switch.two",
                    "state": "on",
                    "last_changed": "2026-01-01T00:30:00+00:00",
                }
            ],
        ]

        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(history),
            entity_ids="switch.one,switch.two",
            start_utc="2026-01-01T00:00:00+00:00",
            end_utc="2026-01-01T01:00:00+00:00",
        )

        assert data["covered_utc_window"]["retention_coverage"] == "PARTIAL"

    @pytest.mark.asyncio
    async def test_retention_follows_the_domain_filter(self, mock_mcp, ha_url, ha_token):
        history = [
            [
                {
                    "entity_id": "switch.a",
                    "state": "off",
                    "last_changed": "2025-12-31T23:50:00+00:00",
                },
                {
                    "entity_id": "switch.a",
                    "state": "on",
                    "last_changed": "2026-01-01T00:10:00+00:00",
                },
            ],
            [
                {
                    "entity_id": "sensor.b",
                    "state": "21",
                    "last_changed": "2026-01-01T00:30:00+00:00",
                }
            ],
        ]

        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(history),
            entity_ids="switch.a,sensor.b",
            domains="switch",
            start_utc="2026-01-01T00:00:00+00:00",
            end_utc="2026-01-01T01:00:00+00:00",
        )

        assert data["covered_utc_window"]["retention_coverage"] == "COVERS_REQUESTED_WINDOW"

    @pytest.mark.asyncio
    async def test_dropped_earlier_baseline_invalidates_the_cursor(
        self, mock_mcp, ha_url, ha_token
    ):
        """A changed per-entity earliest sample is part of the evidence digest."""
        history = [
            [
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": "2025-12-31T23:50:00+00:00",
                }
            ],
            [
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": "2025-12-31T23:55:00+00:00",
                },
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": "2026-01-01T00:10:00+00:00",
                },
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": "2026-01-01T00:30:00+00:00",
                },
            ],
        ]
        holder = {"history": history}

        def request(_url, _token, endpoint, **_kwargs):
            if endpoint.startswith("/api/states/"):
                return {
                    "success": False,
                    "error": "current state unavailable",
                    "error_code": "HTTP_ERROR",
                    "retryable": False,
                }
            return {"success": True, "data": [list(group) for group in holder["history"]]}

        register_history_tools(mock_mcp, ha_url, ha_token)
        with patch("tools.history.make_ha_request", side_effect=request):
            first = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc="2026-01-01T00:00:00+00:00",
                    end_utc="2026-01-01T01:00:00+00:00",
                    limit=1,
                )
            )
            holder["history"] = history[1:]
            second = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc="2026-01-01T00:00:00+00:00",
                    end_utc="2026-01-01T01:00:00+00:00",
                    limit=1,
                    cursor=first["continuation"]["next_cursor"],
                )
            )

        assert first["success"] is True
        assert first["continuation"]["truncated"] is True
        assert second["success"] is False

    @pytest.mark.asyncio
    async def test_dropped_baseline_only_group_invalidates_the_cursor(
        self, mock_mcp, ha_url, ha_token
    ):
        """A baseline-only entity that loses its group cannot flip coverage silently."""
        history = [
            [
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": "2025-12-31T23:50:00+00:00",
                }
            ],
            [
                {
                    "entity_id": "switch.two",
                    "state": "off",
                    "last_changed": "2025-12-31T23:55:00+00:00",
                },
                {
                    "entity_id": "switch.two",
                    "state": "on",
                    "last_changed": "2026-01-01T00:10:00+00:00",
                },
                {
                    "entity_id": "switch.two",
                    "state": "off",
                    "last_changed": "2026-01-01T00:30:00+00:00",
                },
            ],
        ]
        holder = {"history": history}

        def request(_url, _token, endpoint, **_kwargs):
            if endpoint.startswith("/api/states/"):
                return {
                    "success": False,
                    "error": "current state unavailable",
                    "error_code": "HTTP_ERROR",
                    "retryable": False,
                }
            return {"success": True, "data": [list(group) for group in holder["history"]]}

        register_history_tools(mock_mcp, ha_url, ha_token)
        with patch("tools.history.make_ha_request", side_effect=request):
            first = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one,switch.two",
                    start_utc="2026-01-01T00:00:00+00:00",
                    end_utc="2026-01-01T01:00:00+00:00",
                    limit=1,
                )
            )
            holder["history"] = [
                group for group in history if group[0]["entity_id"] != "switch.one"
            ]
            second = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one,switch.two",
                    start_utc="2026-01-01T00:00:00+00:00",
                    end_utc="2026-01-01T01:00:00+00:00",
                    limit=1,
                    cursor=first["continuation"]["next_cursor"],
                )
            )

        assert first["success"] is True
        assert first["covered_utc_window"]["retention_coverage"] == "COVERS_REQUESTED_WINDOW"
        assert first["continuation"]["truncated"] is True
        assert second["success"] is False

    @pytest.mark.asyncio
    async def test_dropped_baseline_between_pages_invalidates_the_cursor(
        self, mock_mcp, ha_url, ha_token
    ):
        baseline_row = {
            "entity_id": "switch.one",
            "state": "off",
            "last_changed": (datetime.now(UTC) - timedelta(minutes=3)).isoformat(),
        }
        first_row = {
            "entity_id": "switch.one",
            "state": "on",
            "last_changed": (datetime.now(UTC) - timedelta(seconds=90)).isoformat(),
        }
        second_row = {
            "entity_id": "switch.one",
            "state": "off",
            "last_changed": (datetime.now(UTC) - timedelta(seconds=30)).isoformat(),
        }
        holder = {"rows": [baseline_row, first_row, second_row]}

        def request(_url, _token, endpoint, **_kwargs):
            if endpoint.startswith("/api/states/"):
                return {
                    "success": False,
                    "error": "current state unavailable",
                    "error_code": "HTTP_ERROR",
                    "retryable": False,
                }
            return {"success": True, "data": [list(holder["rows"])]}

        register_history_tools(mock_mcp, ha_url, ha_token)
        with patch("tools.history.make_ha_request", side_effect=request):
            first = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one", minutes=2, limit=1
                )
            )
            holder["rows"] = [first_row, second_row]
            second = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    minutes=2,
                    limit=1,
                    cursor=first["continuation"]["next_cursor"],
                )
            )

        assert first["success"] is True
        assert first["continuation"]["truncated"] is True
        assert second["success"] is False

    @pytest.mark.asyncio
    async def test_registry_existence_is_reported(self, mock_mcp, ha_url, ha_token, tmp_path):
        storage = tmp_path / ".storage"
        storage.mkdir()
        (storage / "core.entity_registry").write_text(
            '{"data": {"entities": [{"entity_id": "switch.one"}]}}', encoding="utf-8"
        )

        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(
                self._history(),
                current_states={"switch.one": self._current_state("on")},
            ),
            config_path=str(tmp_path),
        )

        assert data["covered_utc_window"]["registry_status"] == "COMPLETE"
        assert data["current_state"]["entities"][0]["registry"] == "EXISTS_IN_REGISTRY"

    @pytest.mark.asyncio
    async def test_entity_missing_from_a_present_registry_is_named(
        self, mock_mcp, ha_url, ha_token, tmp_path
    ):
        storage = tmp_path / ".storage"
        storage.mkdir()
        (storage / "core.entity_registry").write_text(
            '{"data": {"entities": [{"entity_id": "switch.two"}]}}', encoding="utf-8"
        )

        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(
                self._history(),
                current_states={"switch.one": self._current_state("on")},
            ),
            config_path=str(tmp_path),
        )

        assert data["current_state"]["entities"][0]["registry"] == "NOT_IN_REGISTRY"

    @pytest.mark.asyncio
    async def test_unreadable_registry_is_reported_unavailable(
        self, mock_mcp, ha_url, ha_token, tmp_path
    ):
        storage = tmp_path / ".storage"
        storage.mkdir()
        (storage / "core.entity_registry").write_bytes(b"{invalid-utf8\xff")

        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(
                self._history(),
                current_states={"switch.one": self._current_state("on")},
            ),
            config_path=str(tmp_path),
        )

        assert data["covered_utc_window"]["registry_status"] == "REGISTRY_UNAVAILABLE"
        assert data["current_state"]["entities"][0]["registry"] is None

    @pytest.mark.asyncio
    async def test_malformed_registry_rows_are_reported_unavailable(
        self, mock_mcp, ha_url, ha_token, tmp_path
    ):
        storage = tmp_path / ".storage"
        storage.mkdir()
        (storage / "core.entity_registry").write_text(
            '{"data": {"entities": [{}]}}', encoding="utf-8"
        )

        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(
                self._history(),
                current_states={"switch.one": self._current_state("on")},
            ),
            config_path=str(tmp_path),
        )

        assert data["covered_utc_window"]["registry_status"] == "REGISTRY_UNAVAILABLE"
        assert data["current_state"]["entities"][0]["registry"] is None

    @pytest.mark.asyncio
    async def test_no_resolved_entities_skips_current_state(self, mock_mcp, ha_url, ha_token):
        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            _history_and_states(self._history()),
            entity_ids=None,
            domains="climate",
        )

        assert data["covered_utc_window"]["current_state_status"] == "NOT_QUERIED"
        assert data["current_state"]["reason"] == "NO_RESOLVED_ENTITIES"
        assert data["recorder_qualification"]["backend_calls"] == {
            "rest_requests": 1,
            "collector_invocations": 0,
            "trace_invocations": 0,
            "logbook_invocations": 0,
        }


class TestCausalTraceJoin:
    """Issue #53 slice 2: exact-window trace join and causal projection."""

    START = "2026-01-01T00:00:00+00:00"
    END = "2026-01-01T02:00:00+00:00"

    def _history(self):
        return [
            [
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": "2025-12-31T23:50:00+00:00",
                },
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": "2026-01-01T00:30:00+00:00",
                },
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": "2026-01-01T01:30:00+00:00",
                },
            ]
        ]

    def _current_state(self):
        return {
            "entity_id": "switch.one",
            "state": "on",
            "last_changed": "2026-01-01T01:30:00+00:00",
            "last_updated": "2026-01-01T01:30:00+00:00",
            "last_reported": "2026-01-01T01:30:00+00:00",
        }

    async def _run(self, mock_mcp, ha_url, ha_token, collector=None, **kwargs):
        register_history_tools(mock_mcp, ha_url, ha_token)
        patches = [
            patch(
                "tools.history.make_ha_request",
                side_effect=_history_and_states(
                    self._history(), current_states={"switch.one": self._current_state()}
                ),
            )
        ]
        if collector is not None:
            patches.append(patch("tools.traces.collect_execution_evidence", side_effect=collector))
        for item in patches:
            item.start()
        try:
            return json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                    **kwargs,
                )
            )
        finally:
            for item in patches:
                item.stop()

    @pytest.mark.asyncio
    async def test_default_request_does_not_join_traces(self, mock_mcp, ha_url, ha_token):
        calls = []

        def collector(*_args):
            calls.append(_args)
            return {"success": True, "response": {"evidence": []}}

        data = await self._run(mock_mcp, ha_url, ha_token, collector=collector)

        assert data["event_classes"]["automation_trace"] == "NOT_REQUESTED"
        assert data["automation_traces"] == []
        assert data["causal_timeline"]["status"] == "NOT_REQUESTED"
        assert data["causal_timeline"]["links_are_causal"] is False
        assert data["causal_timeline"]["physical_ack"] == "PHYSICAL_ACK_UNKNOWN"
        assert calls == []

    @pytest.mark.asyncio
    async def test_trace_join_uses_the_exact_window(self, mock_mcp, ha_url, ha_token):
        calls = []

        def collector(domain, item_id, run_id, start, end, limit, _url, _token, **kwargs):
            calls.append((domain, item_id, run_id, start, end, limit, kwargs))
            return {
                "success": True,
                "response": {
                    "evidence": [
                        {
                            "run_id": "run-1",
                            "timestamp": {
                                "start": "2026-01-01T01:00:00+00:00",
                                "finish": "2026-01-01T01:00:05+00:00",
                            },
                        }
                    ],
                    "requested_utc_window": {
                        "start_utc": start.isoformat(),
                        "end_utc": end.isoformat(),
                    },
                    "evidence_digest": "sha256:abc123",
                },
            }

        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            collector=collector,
            trace_items="automation.gate_open,script.bedroom_helper",
        )

        assert data["event_classes"]["automation_trace"] == "COLLECTED"
        assert [item["item_id"] for item in data["automation_traces"]] == [
            "gate_open",
            "bedroom_helper",
        ]
        assert data["automation_traces"][0]["run_ids"] == ["run-1"]
        assert data["automation_traces"][0]["evidence_digest"] == "sha256:abc123"
        assert len(calls) == 2
        assert calls[0][0] == "automation" and calls[1][0] == "script"
        assert calls[0][3] == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        assert calls[0][4] == datetime(2026, 1, 1, 2, 0, tzinfo=UTC)
        assert calls[0][6]["strict_window"] is True
        # One history query, one live state read, one session per trace item.
        assert data["recorder_qualification"]["backend_calls"] == {
            "rest_requests": 2,
            "collector_invocations": 3,
            "trace_invocations": 2,
            "logbook_invocations": 1,
        }

    @pytest.mark.asyncio
    async def test_causal_timeline_orders_without_claiming_causation(
        self, mock_mcp, ha_url, ha_token
    ):
        def collector(domain, item_id, run_id, start, end, limit, _url, _token, **kwargs):
            return {
                "success": True,
                "response": {
                    "evidence": [
                        {
                            "run_id": "run-1",
                            "timestamp": {
                                "start": "2026-01-01T01:00:00+00:00",
                                "finish": "2026-01-01T01:00:05+00:00",
                            },
                        }
                    ],
                    "requested_utc_window": {
                        "start_utc": start.isoformat(),
                        "end_utc": end.isoformat(),
                    },
                    "evidence_digest": "sha256:abc123",
                },
            }

        data = await self._run(
            mock_mcp, ha_url, ha_token, collector=collector, trace_items="automation.gate_open"
        )

        timeline = data["causal_timeline"]
        assert timeline["status"] == "TRACE_JOINED"
        assert timeline["links_are_causal"] is False
        assert timeline["physical_ack"] == "PHYSICAL_ACK_UNKNOWN"
        entries = timeline["entries"]
        assert [entry["at_utc"] for entry in entries] == sorted(
            entry["at_utc"] for entry in entries
        )
        state_changes = [entry for entry in entries if entry["kind"] == "STATE_CHANGE"]
        assert state_changes
        assert all(entry["causality"] == "UNPROVEN_TEMPORAL_ADJACENCY" for entry in state_changes)
        assert all(
            entry["missing_link_reason"] == "NO_SHARED_PRODUCER_KEY" for entry in state_changes
        )
        trace_runs = [entry for entry in entries if entry["kind"] == "TRACE_RUN"]
        assert trace_runs[0]["run_id"] == "run-1"
        assert trace_runs[0]["causality"] == "TRACE_RECORDED"

    @pytest.mark.asyncio
    async def test_unavailable_trace_degrades_to_partial(self, mock_mcp, ha_url, ha_token):
        def collector(*_args, **_kwargs):
            return {
                "success": False,
                "error_code": "TRACE_NOT_RETAINED",
                "message": "no runs retained",
                "suggestion": None,
            }

        data = await self._run(
            mock_mcp, ha_url, ha_token, collector=collector, trace_items="automation.gate_open"
        )

        assert data["event_classes"]["automation_trace"] == "PARTIAL"
        assert data["automation_traces"][0]["status"] == "TRACE_NOT_RETAINED"
        assert data["automation_traces"][0]["reason"] == "TRACE_NOT_RETAINED"
        unknown_links = [
            entry for entry in data["causal_timeline"]["entries"] if entry["kind"] == "TRACE_ITEM"
        ]
        assert unknown_links[0]["causality"] == "UNKNOWN_LINK"
        assert unknown_links[0]["missing_link_reason"] == "TRACE_NOT_RETAINED"

    @pytest.mark.asyncio
    async def test_trace_items_are_bounded_and_shaped(self, mock_mcp, ha_url, ha_token):
        too_many = ",".join(f"automation.item_{index}" for index in range(6))
        data = await self._run(mock_mcp, ha_url, ha_token, trace_items=too_many)
        assert data["success"] is False
        assert "limited to 5" in str(data)

        malformed = await self._run(mock_mcp, ha_url, ha_token, trace_items="light.kitchen")
        assert malformed["success"] is False
        assert "is not" in str(malformed)

    @pytest.mark.asyncio
    async def test_continuation_page_does_not_rejoin_traces(self, mock_mcp, ha_url, ha_token):
        calls = []

        def collector(*args, **kwargs):
            calls.append(args)
            return {"success": True, "response": {"evidence": []}}

        first = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            collector=collector,
            trace_items="automation.gate_open",
            limit=1,
        )
        cursor = first["continuation"]["next_cursor"]
        calls.clear()
        second = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            collector=collector,
            trace_items="automation.gate_open",
            limit=1,
            cursor=cursor,
        )

        assert calls == []
        assert second["event_classes"]["automation_trace"] == "NOT_QUERIED"
        assert second["causal_timeline"]["status"] == "NOT_REQUESTED"

    @pytest.mark.asyncio
    async def test_retention_is_baseline_availability_not_continuity(
        self, mock_mcp, ha_url, ha_token
    ):
        data = await self._run(mock_mcp, ha_url, ha_token)

        assert data["covered_utc_window"]["retention_coverage"] == "COVERS_REQUESTED_WINDOW"
        retention = data["retention"]
        assert retention["baseline_available"] is True
        assert retention["retention_support"] == "BASELINE_ONLY"
        assert retention["continuity"] == "NOT_ESTABLISHED"
        assert retention["truncation"] == "NONE"
        assert retention["observed_interval"]["start_utc"] == "2026-01-01T00:30:00+00:00"
        generation = data["runtime_generation"]
        assert generation["recorder_generation"]["status"] == "UNKNOWN"
        assert (
            generation["recorder_generation"]["reason"]
            == "HA_RECORDER_HISTORY_API_EXPOSES_NO_GENERATION_IDENTITY"
        )
        assert "authoritative_source" in generation["ha_boot_generation"]
        # The historical string fields keep their compatibility value.
        assert data["covered_utc_window"]["recorder_generation"] == "UNKNOWN"
        assert (
            data["recorder_qualification"]["bounds"]["backend_event_limit"]
            == "POST_FETCH_FAIL_CLOSED"
        )

    @pytest.mark.asyncio
    async def test_partial_collection_keeps_identities_and_metadata(
        self, mock_mcp, ha_url, ha_token
    ):
        def collector(domain, item_id, run_id, start, end, limit, _url, _token, **_kwargs):
            return {
                "success": True,
                "response": {
                    "evidence": [
                        {
                            "run_id": "run-1",
                            "timestamp": {
                                "start": "2026-01-01T01:00:00+00:00",
                                "finish": "2026-01-01T01:00:05+00:00",
                            },
                        }
                    ],
                    "requested_utc_window": {
                        "start_utc": start.isoformat(),
                        "end_utc": end.isoformat(),
                    },
                    "retention": {"omitted_runs": 1, "skipped_unavailable_runs": 1},
                    "evidence_digest": "sha256:partial",
                },
            }

        data = await self._run(
            mock_mcp, ha_url, ha_token, collector=collector, trace_items="automation.gate_open"
        )

        item = data["automation_traces"][0]
        assert item["status"] == "TRACE_PARTIAL"
        assert item["run_ids"] == ["run-1"]
        assert item["omitted_runs"] == 1
        assert item["skipped_unavailable_runs"] == 1
        assert data["event_classes"]["automation_trace"] == "PARTIAL"

    @pytest.mark.asyncio
    async def test_window_start_after_first_sample_has_no_baseline(
        self, mock_mcp, ha_url, ha_token
    ):
        def history_only(_url, _token, endpoint, **_kwargs):
            return {
                "success": True,
                "data": [
                    [
                        {
                            "entity_id": "switch.one",
                            "state": "off",
                            "last_changed": "2026-01-01T00:30:00+00:00",
                        }
                    ]
                ],
            }

        register_history_tools(mock_mcp, ha_url, ha_token)
        with patch("tools.history.make_ha_request", side_effect=history_only):
            data = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                )
            )

        assert data["retention"]["baseline_available"] is False
        assert data["retention"]["retention_support"] == "PARTIAL_WINDOW"

    @pytest.mark.asyncio
    async def test_exact_config_identifier_with_uppercase_is_accepted(
        self, mock_mcp, ha_url, ha_token
    ):
        seen = []

        def collector(domain, item_id, run_id, start, end, limit, _url, _token, **_kwargs):
            seen.append(item_id)
            return {"success": True, "response": {"evidence": [], "retention": {}}}

        data = await self._run(
            mock_mcp, ha_url, ha_token, collector=collector, trace_items="automation.Gate-Open"
        )

        assert seen == ["Gate-Open"]
        assert data["event_classes"]["automation_trace"] == "PARTIAL"
        assert data["automation_traces"][0]["status"] == "TRACE_NOT_RETAINED"

    @pytest.mark.asyncio
    async def test_oversized_identifier_is_rejected_without_echo(self, mock_mcp, ha_url, ha_token):
        oversized = "automation." + "a" * 200
        data = await self._run(mock_mcp, ha_url, ha_token, trace_items=oversized)

        assert data["success"] is False
        assert data["error"]["code"] == "INVALID_TRACE_ITEM"
        assert "a" * 200 not in json.dumps(data)

    @pytest.mark.asyncio
    async def test_trace_links_survive_a_busy_page(self, mock_mcp, ha_url, ha_token):
        busy = [
            [
                {
                    "entity_id": "switch.one",
                    "state": "off" if index % 2 else "on",
                    "last_changed": f"2026-01-01T{index // 60:02d}:{index % 60:02d}:00+00:00",
                }
                for index in range(55)
            ]
        ]

        def collector(*_args, **_kwargs):
            return {"success": False, "error_code": "TRACE_NOT_RETAINED"}

        register_history_tools(mock_mcp, ha_url, ha_token)
        with (
            patch(
                "tools.history.make_ha_request",
                side_effect=_history_and_states(
                    busy, current_states={"switch.one": self._current_state()}
                ),
            ),
            patch("tools.traces.collect_execution_evidence", side_effect=collector),
        ):
            data = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                    trace_items="automation.gate_open",
                    limit=200,
                )
            )

        timeline = data["causal_timeline"]
        assert len(timeline["entries"]) == 40
        assert any(entry["kind"] == "TRACE_ITEM" for entry in timeline["entries"])
        assert timeline["omitted_entries"] > 0

    def test_history_is_routed_to_the_kernel_blocking_pool(self, mock_mcp, ha_url, ha_token):
        from tools import operations

        register_history_tools(mock_mcp, ha_url, ha_token)
        tool = mock_mcp._tools["get_recent_state_changes"]

        # This is the exact predicate the operation registry uses to choose the
        # bounded worker pool, so a blocking tool cannot silently take the
        # event-loop path.
        assert inspect.iscoroutinefunction(tool)
        assert tool.__module__ in operations._BLOCKING_COROUTINE_MODULES
        assert "tools.history" in operations._BLOCKING_COROUTINE_MODULES

    @pytest.mark.asyncio
    async def test_unreachable_projection_budget_fails_closed(self, mock_mcp, ha_url, ha_token):
        def collector(domain, item_id, run_id, start, end, limit, _url, _token, **_kwargs):
            return {
                "success": True,
                "response": {
                    "evidence": [
                        {
                            "run_id": f"{item_id}-{index}",
                            "timestamp": {"start": "2026-01-01T01:00:00+00:00", "finish": None},
                        }
                        for index in range(3)
                    ],
                    "retention": {"omitted_runs": 0, "skipped_unavailable_runs": 0},
                    "evidence_digest": "sha256:x",
                },
            }

        register_history_tools(mock_mcp, ha_url, ha_token)
        with (
            patch(
                "tools.history.make_ha_request",
                side_effect=_history_and_states(
                    self._history(), current_states={"switch.one": self._current_state()}
                ),
            ),
            patch("tools.traces.collect_execution_evidence", side_effect=collector),
            patch("tools.history.MAX_TRACE_PROJECTION_BYTES", 40),
        ):
            data = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                    trace_items="automation.item_a,automation.item_b",
                )
            )

        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_PROJECTION_OVERSIZED"

    def _shipped(self, traces):
        return len(
            json.dumps({"automation_traces": traces}, indent=2, ensure_ascii=False).encode("utf-8")
        )

    @pytest.mark.asyncio
    async def test_projection_budget_uses_the_shipped_serialization(
        self, mock_mcp, ha_url, ha_token
    ):
        def collector(domain, item_id, run_id, start, end, limit, _url, _token, **_kwargs):
            return {
                "success": True,
                "response": {
                    "evidence": [
                        {
                            "run_id": f"{item_id}-{index}",
                            "timestamp": {"start": "2026-01-01T01:00:00+00:00", "finish": None},
                        }
                        for index in range(3)
                    ],
                    "retention": {"omitted_runs": 0, "skipped_unavailable_runs": 0},
                    "evidence_digest": "sha256:x",
                },
            }

        register_history_tools(mock_mcp, ha_url, ha_token)
        with (
            patch(
                "tools.history.make_ha_request",
                side_effect=_history_and_states(
                    self._history(), current_states={"switch.one": self._current_state()}
                ),
            ),
            patch("tools.traces.collect_execution_evidence", side_effect=collector),
            patch("tools.history.MAX_TRACE_PROJECTION_BYTES", 700),
        ):
            data = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                    trace_items="automation.item_a,automation.item_b",
                )
            )

        projection = data["trace_projection"]
        assert projection["bytes"] == self._shipped(data["automation_traces"])
        assert projection["bytes"] <= 700
        assert projection["truncated"] is True
        assert all(len(item.get("run_windows", [])) <= 1 for item in data["automation_traces"])

    @pytest.mark.asyncio
    async def test_projection_budget_invariant_holds_at_every_size(
        self, mock_mcp, ha_url, ha_token
    ):
        def collector(domain, item_id, run_id, start, end, limit, _url, _token, **_kwargs):
            return {
                "success": True,
                "response": {
                    "evidence": [
                        {
                            "run_id": f"{item_id}-{index}",
                            "timestamp": {"start": "2026-01-01T01:00:00+00:00", "finish": None},
                        }
                        for index in range(3)
                    ],
                    "retention": {"omitted_runs": 0, "skipped_unavailable_runs": 0},
                    "evidence_digest": "sha256:x",
                },
            }

        register_history_tools(mock_mcp, ha_url, ha_token)
        for budget in (60, 120, 300, 600, 1200):
            with (
                patch(
                    "tools.history.make_ha_request",
                    side_effect=_history_and_states(
                        self._history(), current_states={"switch.one": self._current_state()}
                    ),
                ),
                patch("tools.traces.collect_execution_evidence", side_effect=collector),
                patch("tools.history.MAX_TRACE_PROJECTION_BYTES", budget),
            ):
                data = json.loads(
                    await mock_mcp._tools["get_recent_state_changes"](
                        entity_ids="switch.one",
                        start_utc=self.START,
                        end_utc=self.END,
                        trace_items="automation.item_a,automation.item_b",
                    )
                )

            if data["success"]:
                projection = data["trace_projection"]
                assert projection["bytes"] <= budget, (budget, projection)
                assert projection["bytes"] == self._shipped(data["automation_traces"]), budget
            else:
                assert data["error"]["code"] == "TRACE_PROJECTION_OVERSIZED", (budget, data)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


class TestCausalContextLinks:
    """Issue #53 slice 3: shared-context links, Logbook join and UNCHANGED."""

    START = "2026-01-01T00:00:00+00:00"
    END = "2026-01-01T02:00:00+00:00"
    CONTEXT = "01ARZ3VekM4Fh9gJb2CmPqXd6S"

    def _history(self, in_window_context=CONTEXT, oversized_context=False):
        context = (
            {"id": "x" * 200, "user_id": None}
            if oversized_context
            else {
                "id": in_window_context,
                "user_id": None,
            }
        )
        return [
            [
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": "2025-12-31T23:50:00+00:00",
                },
                {
                    "entity_id": "switch.one",
                    "state": "off",
                    "last_changed": "2026-01-01T00:30:00+00:00",
                    "context": {"id": "01DIFFERENTcontext0000000000", "user_id": None},
                },
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": "2026-01-01T01:30:00+00:00",
                    "context": context,
                },
            ]
        ]

    def _current_state(self):
        return {
            "entity_id": "switch.one",
            "state": "on",
            "last_changed": "2026-01-01T01:30:00+00:00",
            "last_updated": "2026-01-01T01:30:00+00:00",
            "last_reported": "2026-01-01T01:30:00+00:00",
        }

    def _trace_collector(self, item_id="gate_open", context_id=CONTEXT):
        def collector(domain, item, run_id, start, end, limit, _url, _token, **kwargs):
            return {
                "success": True,
                "response": {
                    "evidence": [
                        {
                            "run_id": "run-1",
                            "timestamp": {
                                "start": "2026-01-01T01:29:00+00:00",
                                "finish": "2026-01-01T01:29:05+00:00",
                            },
                            "context": {"id": context_id, "parent_id": None, "user_id": None},
                            "trigger": {"platform": "state"},
                            "script_execution": "finished",
                            "not_triggered": False,
                        }
                    ],
                    "requested_utc_window": {
                        "start_utc": start.isoformat(),
                        "end_utc": end.isoformat(),
                    },
                    "evidence_digest": "sha256:aaa111",
                },
            }

        return collector

    def _logbook_collector(self, context_id=CONTEXT, item_id=None, run_id=None, capture=None):
        def collector(_url, _token, start_utc, end_utc, entity_ids):
            if capture is not None:
                capture.append(list(entity_ids))
            return {
                "success": True,
                "evidence": {
                    "schema": "ha-logbook-evidence/v1",
                    "mode": "ENTITY_SCOPED",
                    "requested_utc_window": {"start_utc": start_utc, "end_utc": end_utc},
                    "entity_scope": list(entity_ids),
                    "context_membership": "CONFIRMED_BY_UPSTREAM_CONTEXT_ID",
                    "entries": [
                        {
                            "entity_id": "switch.one",
                            "domain": "switch",
                            "item_id": item_id,
                            "run_id": run_id,
                            "context_id": context_id,
                            "source": "state changed",
                            "when": "2026-01-01T01:30:00+00:00",
                            "message": "switch turned on",
                            "name": "Switch",
                            "membership": "QUALIFIED_BY_REQUEST_SCOPE",
                        }
                    ],
                    "excluded_entries": 0,
                    "rejected_rows": 0,
                    "coverage": "LOGBOOK_HUMANIFIED_EVENTS_ONLY",
                },
            }

        return collector

    async def _run(
        self,
        mock_mcp,
        ha_url,
        ha_token,
        trace_collector=None,
        logbook_collector=None,
        request_spy=None,
        history=None,
        **kwargs,
    ):
        register_history_tools(mock_mcp, ha_url, ha_token)
        side_effect = _history_and_states(
            history if history is not None else self._history(),
            current_states={"switch.one": self._current_state()},
        )
        if request_spy is not None:
            wrapped = request_spy
            original = side_effect

            def counted(_url, _token, endpoint, **kw):
                wrapped.append(endpoint)
                return original(_url, _token, endpoint, **kw)

            side_effect = counted
        patches = [patch("tools.history.make_ha_request", side_effect=side_effect)]
        if trace_collector is not None:
            patches.append(
                patch("tools.traces.collect_execution_evidence", side_effect=trace_collector)
            )
        if logbook_collector is not None:
            patches.append(
                patch(
                    "tools.logbook_evidence.collect_logbook_entity_events",
                    side_effect=logbook_collector,
                )
            )
        for item in patches:
            item.start()
        try:
            return json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                    **kwargs,
                )
            )
        finally:
            for item in patches:
                item.stop()

    @pytest.mark.asyncio
    async def test_shared_context_id_confirms_state_change_link(self, mock_mcp, ha_url, ha_token):
        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            trace_collector=self._trace_collector(),
            trace_items="automation.gate_open",
        )

        timeline = data["causal_timeline"]
        assert timeline["links_are_causal"] is False
        assert timeline["positive_links"] == 1
        confirmed = [
            entry
            for entry in timeline["entries"]
            if entry["causality"] == "CONFIRMED_BY_SHARED_CONTEXT_ID"
        ]
        assert len(confirmed) == 1
        assert confirmed[0]["entity_id"] == "switch.one"
        assert confirmed[0]["context_id"] == self.CONTEXT
        assert "automation_traces[0]" in confirmed[0]["evidence_ref"]
        other = [
            entry
            for entry in timeline["entries"]
            if entry["kind"] == "STATE_CHANGE"
            and entry["causality"] == "UNPROVEN_TEMPORAL_ADJACENCY"
        ]
        assert len(other) == 1
        assert other[0]["missing_link_reason"] == "NO_SHARED_PRODUCER_KEY"

    @pytest.mark.asyncio
    async def test_logbook_echo_confirms_upstream_context_link(self, mock_mcp, ha_url, ha_token):
        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            trace_collector=self._trace_collector(),
            logbook_collector=self._logbook_collector(),
            trace_items="automation.gate_open",
        )

        assert data["event_classes"]["logbook"] == "LOGBOOK_PARTIAL"
        entity_section = data["logbook_evidence"][0]
        assert entity_section["status"] == "LOGBOOK_COLLECTED"
        timeline = data["causal_timeline"]
        linked = [
            entry
            for entry in timeline["entries"]
            if entry["kind"] == "LOGBOOK_ENTRY"
            and entry["causality"] == "CONFIRMED_BY_UPSTREAM_CONTEXT_ID"
        ]
        import json as _j

        print("SECTIONS:", _j.dumps(data["logbook_evidence"])[:600])
        print("REFS:", [e["evidence_ref"] for e in linked])
        print("SEC2:", _j.dumps(data["logbook_evidence"][1])[:400])
        assert len(linked) == 1
        assert linked[0]["context_id"] == self.CONTEXT

    @pytest.mark.asyncio
    async def test_conflicting_item_identity_demotes_link(self, mock_mcp, ha_url, ha_token):
        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            trace_collector=self._trace_collector(),
            logbook_collector=self._logbook_collector(item_id="script.other"),
        )

        timeline = data["causal_timeline"]
        demoted = [entry for entry in timeline["entries"] if entry["kind"] == "LOGBOOK_ENTRY"]
        assert len(demoted) == 1
        assert demoted[0]["causality"] == "UNPROVEN_TEMPORAL_ADJACENCY"
        assert demoted[0]["missing_link_reason"] == "NO_SHARED_PRODUCER_KEY"

    @pytest.mark.asyncio
    async def test_if_none_match_short_circuits_downstream_reads(self, mock_mcp, ha_url, ha_token):
        endpoints = []
        first = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            request_spy=endpoints,
            logbook_collector=self._logbook_collector(),
        )
        states_before = endpoints.count("/api/states/switch.one")
        assert states_before == 1

        digest = first["evidence_digest"].split(":", 1)[1]
        endpoints.clear()
        second = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            request_spy=endpoints,
            if_none_match=digest,
        )

        assert second["unchanged"] is True
        assert second["scope"] == "RECORDER_UNCHANGED"
        assert second["rechecked_sources"] == ["RECORDER"]
        assert second["unrechecked_sources"] == ["CURRENT_STATE", "TRACES", "LOGBOOK"]
        assert second["joined_verdict"] == "JOINED_UNVERIFIED"
        assert [endpoint.split("?")[0] for endpoint in endpoints] == [
            "/api/history/period/2026-01-01T00:00:00+00:00"
        ]

    @pytest.mark.asyncio
    async def test_if_none_match_mismatch_returns_full_response(self, mock_mcp, ha_url, ha_token):
        first = await self._run(mock_mcp, ha_url, ha_token)
        digest = first["evidence_digest"].split(":", 1)[1]
        other = "f" * 64
        second = await self._run(mock_mcp, ha_url, ha_token, if_none_match=other)

        assert "unchanged" not in second
        assert second["evidence_digest"] == first["evidence_digest"]
        assert digest != other

    @pytest.mark.asyncio
    async def test_if_none_match_invalid_is_typed_before_io(self, mock_mcp, ha_url, ha_token):
        endpoints = []
        data = await self._run(
            mock_mcp, ha_url, ha_token, request_spy=endpoints, if_none_match="nothex"
        )

        assert data["success"] is False
        assert data["error"]["code"] == "INVALID_IF_NONE_MATCH"
        assert endpoints == []

    @pytest.mark.asyncio
    async def test_cursor_rejects_if_none_match(self, mock_mcp, ha_url, ha_token):
        first = await self._run(mock_mcp, ha_url, ha_token, limit=1)
        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            if_none_match="a" * 64,
            cursor=first["continuation"]["next_cursor"],
        )

        assert data["success"] is False
        assert data["error"]["code"] == "INVALID_ARGUMENTS"

    @pytest.mark.asyncio
    async def test_joined_digest_moves_with_trace_content_only_change(
        self, mock_mcp, ha_url, ha_token
    ):
        holder = {"digest": "sha256:aaa111"}
        history = self._history()

        def collector(domain, item, run_id, start, end, limit, _url, _token, **kwargs):
            return {
                "success": True,
                "response": {
                    "evidence": [
                        {
                            "run_id": "run-1",
                            "timestamp": {"start": "2026-01-01T01:29:00+00:00", "finish": None},
                        }
                    ],
                    "requested_utc_window": {
                        "start_utc": start.isoformat(),
                        "end_utc": end.isoformat(),
                    },
                    "evidence_digest": holder["digest"],
                },
            }

        first = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            trace_collector=collector,
            logbook_collector=self._logbook_collector(),
            history=history,
            trace_items="automation.gate_open",
        )
        holder["digest"] = "sha256:bbb222"
        second = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            trace_collector=collector,
            logbook_collector=self._logbook_collector(),
            history=history,
            trace_items="automation.gate_open",
        )

        assert first["evidence_digest"] == second["evidence_digest"]
        assert first["joined_evidence"]["digest"] != second["joined_evidence"]["digest"]
        assert set(second["joined_evidence"]["scope"]) == {
            "RECORDER",
            "CURRENT_STATE",
            "TRACES",
            "LOGBOOK",
        }

    @pytest.mark.asyncio
    async def test_continuation_reports_recorder_only_joined_scope(
        self, mock_mcp, ha_url, ha_token
    ):
        first = await self._run(mock_mcp, ha_url, ha_token, limit=1)
        second = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            limit=1,
            cursor=first["continuation"]["next_cursor"],
        )

        assert second["joined_evidence"]["scope"] == ["RECORDER"]
        assert second["joined_evidence"]["reason"] == "CONTINUATION_RECORDER_ONLY"

    @pytest.mark.asyncio
    async def test_logbook_entity_selection_truncates_and_counts(self, mock_mcp, ha_url, ha_token):
        capture = []
        entities = ",".join(f"switch.entity{i}" for i in range(11))
        register_history_tools(mock_mcp, ha_url, ha_token)
        history = [
            [
                {
                    "entity_id": "switch.entity0",
                    "state": "on",
                    "last_changed": "2026-01-01T01:30:00+00:00",
                }
            ]
        ]
        with (
            patch(
                "tools.history.make_ha_request",
                side_effect=_history_and_states(history),
            ),
            patch(
                "tools.logbook_evidence.collect_logbook_entity_events",
                side_effect=self._logbook_collector(capture=capture),
            ),
        ):
            data = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids=entities,
                    start_utc=self.START,
                    end_utc=self.END,
                )
            )

        assert len(capture[0]) == 10
        logbook = data["logbook_evidence"][0]
        assert logbook["entities_truncated"] == 1
        assert logbook["status"] == "LOGBOOK_PARTIAL"

    @pytest.mark.asyncio
    async def test_oversized_context_id_is_counted_and_row_survives(
        self, mock_mcp, ha_url, ha_token
    ):
        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            history=self._history(oversized_context=True),
            trace_collector=self._trace_collector(),
        )

        assert data["recorder_qualification"]["row_kinds"]["malformed_context"] == 1
        timeline = data["causal_timeline"]
        assert timeline["positive_links"] == 0
        assert all(
            entry["causality"] != "CONFIRMED_BY_SHARED_CONTEXT_ID" for entry in timeline["entries"]
        )


class TestContextScopedCausalQualification:
    """Issue #53: context-scoped Logbook queries tie observations to executions."""

    START = "2026-01-01T00:00:00+00:00"
    END = "2026-01-01T02:00:00+00:00"
    CONTEXT = "01ARZ3VekM4Fh9gJb2CmPqXd6S"

    def _history(self):
        # Recorder rows carry NO context: upstream History does not expose it.
        return [
            [
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": "2026-01-01T01:30:00+00:00",
                }
            ]
        ]

    def _current_state(self):
        return {
            "entity_id": "switch.one",
            "state": "on",
            "last_changed": "2026-01-01T01:30:00+00:00",
            "last_updated": "2026-01-01T01:30:00+00:00",
            "last_reported": "2026-01-01T01:30:00+00:00",
        }

    def _trace_collector(self, context_id=CONTEXT):
        def collector(domain, item, run_id, start, end, limit, _url, _token, **kwargs):
            return {
                "success": True,
                "response": {
                    "evidence": [
                        {
                            "run_id": "run-1",
                            "timestamp": {"start": "2026-01-01T01:29:00+00:00", "finish": None},
                            "context": {"id": context_id, "parent_id": None, "user_id": None},
                        }
                    ],
                    "requested_utc_window": {
                        "start_utc": start.isoformat(),
                        "end_utc": end.isoformat(),
                    },
                    "evidence_digest": "sha256:aaa111",
                },
            }

        return collector

    def _entity_collector(self):
        def collector(_url, _token, start_utc, end_utc, entity_ids):
            return {
                "success": True,
                "evidence": {
                    "entries": [],
                    "excluded_entries": 0,
                    "rejected_rows": 0,
                    "coverage": "LOGBOOK_HUMANIFIED_EVENTS_ONLY",
                },
            }

        return collector

    def _context_collector(self, membership="CONFIRMED_BY_UPSTREAM_CONTEXT_ID", capture=None):
        def collector(_url, _token, start_utc, end_utc, context_id, allowed_entities):
            if capture is not None:
                capture.append((context_id, list(allowed_entities)))
            return {
                "success": True,
                "evidence": {
                    "context_membership": membership,
                    "entries": [
                        {
                            "entity_id": "switch.one",
                            "domain": "switch",
                            "context_id": self.CONTEXT,
                            "when": "2026-01-01T01:30:00+00:00",
                            "state": "on",
                            "record_kind": "STATE_OBSERVATION",
                            "membership": membership,
                        }
                    ]
                    if membership == "CONFIRMED_BY_UPSTREAM_CONTEXT_ID"
                    else [],
                    "excluded_entries": 0,
                },
            }

        return collector

    async def _run(self, mock_mcp, ha_url, ha_token, context_collector, **kwargs):
        register_history_tools(mock_mcp, ha_url, ha_token)
        with (
            patch(
                "tools.history.make_ha_request",
                side_effect=_history_and_states(
                    self._history(), current_states={"switch.one": self._current_state()}
                ),
            ),
            patch(
                "tools.traces.collect_execution_evidence",
                side_effect=self._trace_collector(),
            ),
            patch(
                "tools.logbook_evidence.collect_logbook_entity_events",
                side_effect=self._entity_collector(),
            ),
            patch(
                "tools.logbook_evidence.collect_logbook_context_events",
                side_effect=context_collector,
            ),
        ):
            return json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                    trace_items="automation.gate_open",
                    **kwargs,
                )
            )

    @pytest.mark.asyncio
    async def test_confirmed_context_query_ties_state_observation_to_execution(
        self, mock_mcp, ha_url, ha_token
    ):
        data = await self._run(mock_mcp, ha_url, ha_token, self._context_collector())

        timeline = data["causal_timeline"]
        assert timeline["positive_links"] == 1
        confirmed = [
            entry
            for entry in timeline["entries"]
            if entry["causality"] == "CONFIRMED_BY_LOGBOOK_CONTEXT_QUERY"
        ]
        assert len(confirmed) == 1
        assert confirmed[0]["entity_id"] == "switch.one"
        assert confirmed[0]["evidence_ref"] == "logbook_evidence[1].entries[0]+changes[0]"
        logbook_sections = [
            section
            for section in data["logbook_evidence"]
            if section.get("provenance") == "CONTEXT_SCOPED_QUERY"
        ]
        assert len(logbook_sections) == 1
        assert logbook_sections[0]["membership"] == "CONFIRMED_BY_UPSTREAM_CONTEXT_ID"

    @pytest.mark.asyncio
    async def test_unconfirmed_context_query_does_not_link(self, mock_mcp, ha_url, ha_token):
        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            self._context_collector(membership="QUALIFIED_BY_REQUEST_SCOPE"),
        )

        timeline = data["causal_timeline"]
        assert timeline["positive_links"] == 0
        assert all(
            entry["causality"] == "UNPROVEN_TEMPORAL_ADJACENCY"
            for entry in timeline["entries"]
            if entry["kind"] == "STATE_CHANGE"
        )

    @pytest.mark.asyncio
    async def test_context_queries_are_bounded(self, mock_mcp, ha_url, ha_token):
        capture = []
        contexts = [f"01ARZ3VekM4Fh9gJb2CmPqXd{i:02d}" for i in range(6)]

        def many_trace_collector(domain, item, run_id, start, end, limit, _url, _token, **kwargs):
            return {
                "success": True,
                "response": {
                    "evidence": [
                        {
                            "run_id": f"run-{i}",
                            "timestamp": {"start": "2026-01-01T01:29:00+00:00", "finish": None},
                            "context": {"id": context, "parent_id": None, "user_id": None},
                        }
                        for i, context in enumerate(contexts)
                    ],
                    "requested_utc_window": {
                        "start_utc": start.isoformat(),
                        "end_utc": end.isoformat(),
                    },
                    "evidence_digest": "sha256:aaa111",
                },
            }

        register_history_tools(mock_mcp, ha_url, ha_token)
        with (
            patch(
                "tools.history.make_ha_request",
                side_effect=_history_and_states(
                    self._history(), current_states={"switch.one": self._current_state()}
                ),
            ),
            patch(
                "tools.traces.collect_execution_evidence",
                side_effect=many_trace_collector,
            ),
            patch(
                "tools.logbook_evidence.collect_logbook_entity_events",
                side_effect=self._entity_collector(),
            ),
            patch(
                "tools.logbook_evidence.collect_logbook_context_events",
                side_effect=self._context_collector(capture=capture),
            ),
        ):
            data = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                    trace_items="automation.gate_open",
                )
            )

        assert len(capture) == 5
        queried = {context_id for context_id, _allowed in capture}
        assert queried <= set(contexts)
        logbook_calls = data["recorder_qualification"]["backend_calls"]["logbook_invocations"]
        assert logbook_calls == 6


class TestJoinedDigestCurrentStateSensitivity:
    """Joined evidence must move when live observations change under a frozen Recorder."""

    START = "2026-01-01T00:00:00+00:00"
    END = "2026-01-01T02:00:00+00:00"

    def _history(self):
        return [
            [
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": "2026-01-01T01:30:00+00:00",
                }
            ]
        ]

    @pytest.mark.asyncio
    async def test_current_state_flip_moves_joined_digest_only(self, mock_mcp, ha_url, ha_token):
        holder = {"state": "on"}
        register_history_tools(mock_mcp, ha_url, ha_token)

        def request(_url, _token, endpoint, **_kw):
            if endpoint.startswith("/api/states/"):
                return {
                    "success": True,
                    "data": {
                        "entity_id": "switch.one",
                        "state": holder["state"],
                        "last_changed": "2026-01-01T01:30:00+00:00",
                        "last_updated": "2026-01-01T01:30:00+00:00",
                        "last_reported": "2026-01-01T01:30:00+00:00",
                    },
                }
            return {"success": True, "data": self._history()}

        with patch("tools.history.make_ha_request", side_effect=request):
            first = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                )
            )
            holder["state"] = "off"
            second = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                )
            )

        assert first["evidence_digest"] == second["evidence_digest"]
        assert first["joined_evidence"]["digest"] != second["joined_evidence"]["digest"]
        assert second["current_state"]["entities"][0]["state"] == "off"


class TestRepairRegressions:
    """PR #86 review findings: caps, conflict blocking, budget placement, replay scope."""

    START = "2026-01-01T00:00:00+00:00"
    END = "2026-01-01T02:00:00+00:00"
    CONTEXT = "01ARZ3VekM4Fh9gJb2CmPqXd6S"

    async def _run(
        self, mock_mcp, ha_url, ha_token, history, trace_c, ent_c, ctx_c, budget=1.0, **kw
    ):
        register_history_tools(mock_mcp, ha_url, ha_token)
        patches = [
            patch("tools.history.make_ha_request", side_effect=_history_and_states(history)),
            patch("tools.traces.collect_execution_evidence", side_effect=trace_c),
            patch("tools.logbook_evidence.collect_logbook_entity_events", side_effect=ent_c),
            patch("tools.logbook_evidence.collect_logbook_context_events", side_effect=ctx_c),
            patch("tools.invocation.remaining_budget_seconds", return_value=budget),
        ]
        for item in patches:
            item.start()
        try:
            return json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                    trace_items="automation.gate_open",
                    **kw,
                )
            )
        finally:
            for item in patches:
                item.stop()

    @staticmethod
    def _trace(context_id="01ARZ3VekM4Fh9gJb2CmPqXd6S"):
        def collector(domain, item, run_id, start, end, limit, _u, _t, **k):
            return {
                "success": True,
                "response": {
                    "evidence": [
                        {
                            "run_id": "r",
                            "timestamp": {"start": start.isoformat(), "finish": None},
                            "context": {"id": context_id, "parent_id": None, "user_id": None},
                        }
                    ],
                    "requested_utc_window": {
                        "start_utc": start.isoformat(),
                        "end_utc": end.isoformat(),
                    },
                    "evidence_digest": "sha256:t",
                },
            }

        return collector

    @staticmethod
    def _ent():
        return lambda *a, **k: {
            "success": True,
            "evidence": {"entries": [], "excluded_entries": 0, "rejected_rows": 0},
        }

    @pytest.mark.asyncio
    async def test_timeline_cap_bounds_confirmed_entries(self, mock_mcp, ha_url, ha_token):
        stamps = [f"2026-01-01T01:{m:02d}:00+00:00" for m in range(45)]
        history = [
            [
                {"entity_id": "switch.one", "state": str(i), "last_changed": stamp}
                for i, stamp in enumerate(stamps)
            ]
        ]

        def ctx_c(_u, _t, s, e, cid, allowed):
            return {
                "success": True,
                "evidence": {
                    "context_membership": "CONFIRMED_BY_UPSTREAM_CONTEXT_ID",
                    "entries": [
                        {"entity_id": "switch.one", "context_id": self.CONTEXT, "when": stamp}
                        for stamp in stamps
                    ],
                    "excluded_entries": 0,
                },
            }

        data = await self._run(
            mock_mcp, ha_url, ha_token, history, self._trace(), self._ent(), ctx_c
        )
        timeline = data["causal_timeline"]
        assert len(timeline["entries"]) <= 40
        assert timeline["omitted_entries"] >= 5
        for entry in timeline["entries"]:
            if entry["causality"] == "CONFIRMED_BY_LOGBOOK_CONTEXT_QUERY":
                assert entry["missing_link_reason"] is None

    @pytest.mark.asyncio
    async def test_ambiguous_context_query_match_stays_unknown(self, mock_mcp, ha_url, ha_token):
        stamp = "2026-01-01T01:30:00+00:00"
        history = [[{"entity_id": "switch.one", "state": "on", "last_changed": stamp}]]

        def ctx_c(_u, _t, s, e, cid, allowed):
            return {
                "success": True,
                "evidence": {
                    "context_membership": "CONFIRMED_BY_UPSTREAM_CONTEXT_ID",
                    "entries": [
                        {
                            "entity_id": "switch.one",
                            "context_id": self.CONTEXT,
                            "when": stamp,
                            "state": "on",
                            "record_kind": "STATE_OBSERVATION",
                        },
                        {
                            "entity_id": "switch.one",
                            "context_id": self.CONTEXT,
                            "when": stamp,
                            "state": "on",
                            "record_kind": "STATE_OBSERVATION",
                        },
                    ],
                    "excluded_entries": 0,
                },
            }

        data = await self._run(
            mock_mcp, ha_url, ha_token, history, self._trace(), self._ent(), ctx_c
        )
        entry = [e for e in data["causal_timeline"]["entries"] if e["kind"] == "STATE_CHANGE"][0]
        assert entry["causality"] == "UNPROVEN_TEMPORAL_ADJACENCY"
        assert entry["missing_link_reason"] == "AMBIGUOUS_CONTEXT_QUERY_MATCH"

    @pytest.mark.asyncio
    async def test_conflicting_recorder_context_blocks_query_promotion(
        self, mock_mcp, ha_url, ha_token
    ):
        stamp = "2026-01-01T01:30:00+00:00"
        other = "01ARZ3VekM4Fh9gJb2CmPqXdZZZ"
        history = [
            [
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": stamp,
                    "context": {"id": other, "user_id": None},
                }
            ]
        ]

        def ctx_c(_u, _t, s, e, cid, allowed):
            return {
                "success": True,
                "evidence": {
                    "context_membership": "CONFIRMED_BY_UPSTREAM_CONTEXT_ID",
                    "entries": [
                        {
                            "entity_id": "switch.one",
                            "context_id": self.CONTEXT,
                            "when": stamp,
                            "state": "on",
                            "record_kind": "STATE_OBSERVATION",
                        }
                    ],
                    "excluded_entries": 0,
                },
            }

        data = await self._run(
            mock_mcp, ha_url, ha_token, history, self._trace(), self._ent(), ctx_c
        )
        entry = [e for e in data["causal_timeline"]["entries"] if e["kind"] == "STATE_CHANGE"][0]
        assert entry["causality"] == "UNPROVEN_TEMPORAL_ADJACENCY"
        assert entry["missing_link_reason"] == "CONTEXT_IDENTITY_CONFLICT"

    @pytest.mark.asyncio
    async def test_budget_zero_blocks_trace_dispatch(self, mock_mcp, ha_url, ha_token):
        calls = []

        def trace_c(*a, **k):
            calls.append(a)
            return {"success": False, "error_code": "TRACE_UNAVAILABLE"}

        history = [
            [
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": "2026-01-01T01:30:00+00:00",
                }
            ]
        ]
        data = await self._run(
            mock_mcp,
            ha_url,
            ha_token,
            history,
            trace_c,
            self._ent(),
            lambda *a, **k: {"success": False, "error_code": "LOGBOOK_UNAVAILABLE"},
            budget=0.0,
        )
        assert data["success"] is False
        assert data["error"]["code"] == "DEADLINE_EXCEEDED"
        assert calls == []

    @pytest.mark.asyncio
    async def test_context_query_skipped_when_budget_spent(self, mock_mcp, ha_url, ha_token):
        stamps = ["2026-01-01T01:30:00+00:00", "2026-01-01T01:40:00+00:00"]
        history = [
            [
                {"entity_id": "switch.one", "state": s, "last_changed": t}
                for s, t in zip(("on", "off"), stamps)
            ]
        ]
        budgets = iter([1.0, 1.0, 0.0])
        seen = []

        def ctx_c(_u, _t, s, e, cid, allowed):
            seen.append(cid)
            return {
                "success": True,
                "evidence": {
                    "context_membership": "CONFIRMED_BY_UPSTREAM_CONTEXT_ID",
                    "entries": [],
                    "excluded_entries": 0,
                },
            }

        def budget_side():
            try:
                return next(budgets)
            except StopIteration:
                return 100.0

        register_history_tools(mock_mcp, ha_url, ha_token)
        with (
            patch("tools.history.make_ha_request", side_effect=_history_and_states(history)),
            patch("tools.traces.collect_execution_evidence", side_effect=self._trace()),
            patch("tools.logbook_evidence.collect_logbook_entity_events", side_effect=self._ent()),
            patch("tools.logbook_evidence.collect_logbook_context_events", side_effect=ctx_c),
            patch("tools.invocation.remaining_budget_seconds", side_effect=lambda: budget_side()),
        ):
            data = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                    trace_items="automation.gate_open",
                )
            )
        assert len(seen) == 0
        skipped = [s for s in data["logbook_evidence"] if s["status"] == "LOGBOOK_SKIPPED_BUDGET"]
        assert len(skipped) == 1
        assert (
            data["recorder_qualification"]["resource_accounting"]["logbook_context_queries"][
                "skipped_due_to_budget"
            ]
            == 1
        )

    @pytest.mark.asyncio
    async def test_replay_digest_binds_requested_selection(self, mock_mcp, ha_url, ha_token):
        empty: list = []
        register_history_tools(mock_mcp, ha_url, ha_token)
        with patch("tools.history.make_ha_request", side_effect=_history_and_states(empty)):
            first = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one", start_utc=self.START, end_utc=self.END
                )
            )
            second = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.two", start_utc=self.START, end_utc=self.END
                )
            )
        assert first["evidence_digest"] != second["evidence_digest"]
        with patch("tools.history.make_ha_request", side_effect=_history_and_states(empty)):
            replay = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.two",
                    start_utc=self.START,
                    end_utc=self.END,
                    if_none_match=first["evidence_digest"].split(":", 1)[1],
                )
            )
        assert replay.get("unchanged") is not True


class TestIdentityGateHardening:
    """#89 follow-up: rejected identity must block every correlation path."""

    START = "2026-01-01T00:00:00+00:00"
    END = "2026-01-01T02:00:00+00:00"
    CONTEXT = "01ARZ3VekM4Fh9gJb2CmPqXd6S"

    def _history(self):
        return [
            [
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": "2026-01-01T01:30:00+00:00",
                }
            ]
        ]

    async def _run(self, mock_mcp, ha_url, ha_token, ctx_entries):
        register_history_tools(mock_mcp, ha_url, ha_token)

        def trace_c(*_a, **_k):
            return {
                "success": True,
                "response": {
                    "evidence": [
                        {
                            "run_id": "run-A",
                            "timestamp": {"start": "2026-01-01T01:29:00+00:00", "finish": None},
                            "context": {"id": self.CONTEXT, "parent_id": None, "user_id": None},
                        }
                    ],
                    "requested_utc_window": {
                        "start_utc": "2026-01-01T00:00:00+00:00",
                        "end_utc": "2026-01-01T02:00:00+00:00",
                    },
                    "evidence_digest": "sha256:t",
                },
            }

        def ent_c(*_a, **_k):
            return {
                "success": True,
                "evidence": {"entries": [], "excluded_entries": 0, "rejected_rows": 0},
            }

        def ctx_c(*_a, **_k):
            return {
                "success": True,
                "evidence": {
                    "context_membership": "CONFIRMED_BY_UPSTREAM_CONTEXT_ID",
                    "entries": ctx_entries,
                    "excluded_entries": 0,
                },
            }

        with (
            patch(
                "tools.history.make_ha_request", side_effect=_history_and_states(self._history())
            ),
            patch("tools.traces.collect_execution_evidence", side_effect=trace_c),
            patch("tools.logbook_evidence.collect_logbook_entity_events", side_effect=ent_c),
            patch("tools.logbook_evidence.collect_logbook_context_events", side_effect=ctx_c),
        ):
            return json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                    trace_items="automation.gate_open",
                )
            )

    @pytest.mark.asyncio
    async def test_conflicting_run_identity_blocks_fallback_promotion(
        self, mock_mcp, ha_url, ha_token
    ):
        entries = [
            {
                "entity_id": "switch.one",
                "context_id": self.CONTEXT,
                "when": "2026-01-01T01:30:00+00:00",
                "state": "on",
                "record_kind": "STATE_OBSERVATION",
                "item_id": "other_item",
                "run_id": "run-B",
            }
        ]
        data = await self._run(mock_mcp, ha_url, ha_token, entries)

        entry = [e for e in data["causal_timeline"]["entries"] if e["kind"] == "STATE_CHANGE"][0]
        assert entry["causality"] == "UNPROVEN_TEMPORAL_ADJACENCY"
        assert entry["missing_link_reason"] == "CONTEXT_IDENTITY_CONFLICT"
        logbook_rows = [
            e for e in data["causal_timeline"]["entries"] if e["kind"] == "LOGBOOK_ENTRY"
        ]
        assert logbook_rows[0]["missing_link_reason"] == "CONTEXT_IDENTITY_CONFLICT"

    @pytest.mark.asyncio
    async def test_state_mismatch_blocks_fallback_promotion(self, mock_mcp, ha_url, ha_token):
        entries = [
            {
                "entity_id": "switch.one",
                "context_id": self.CONTEXT,
                "when": "2026-01-01T01:30:00+00:00",
                "state": "off",
                "record_kind": "STATE_OBSERVATION",
                "item_id": "gate_open",
                "run_id": "run-A",
            }
        ]
        data = await self._run(mock_mcp, ha_url, ha_token, entries)

        entry = [e for e in data["causal_timeline"]["entries"] if e["kind"] == "STATE_CHANGE"][0]
        assert entry["causality"] == "UNPROVEN_TEMPORAL_ADJACENCY"
        assert entry["missing_link_reason"] == "OBSERVATION_STATE_MISMATCH"

    @pytest.mark.asyncio
    async def test_matching_state_observation_promotes(self, mock_mcp, ha_url, ha_token):
        entries = [
            {
                "entity_id": "switch.one",
                "context_id": self.CONTEXT,
                "when": "2026-01-01T01:30:00+00:00",
                "state": "on",
                "record_kind": "STATE_OBSERVATION",
                "item_id": "gate_open",
                "run_id": "run-A",
            }
        ]
        data = await self._run(mock_mcp, ha_url, ha_token, entries)

        entry = [e for e in data["causal_timeline"]["entries"] if e["kind"] == "STATE_CHANGE"][0]
        assert entry["causality"] == "CONFIRMED_BY_LOGBOOK_CONTEXT_QUERY"
        assert entry["missing_link_reason"] is None
        assert entry["evidence_ref"] == "logbook_evidence[1].entries[0]+changes[0]"


class TestObservationQualificationHardening:
    """Post-#90: per-observation scope and lossless state identity."""

    START = "2026-01-01T00:00:00+00:00"
    END = "2026-01-01T02:00:00+00:00"
    CONTEXT = "01ARZ3VekM4Fh9gJb2CmPqXd6S"

    def _history(self, state="on"):
        return [
            [
                {
                    "entity_id": "switch.one",
                    "state": state,
                    "last_changed": "2026-01-01T01:30:00+00:00",
                }
            ]
        ]

    async def _run(self, mock_mcp, ha_url, ha_token, ctx_entries):
        register_history_tools(mock_mcp, ha_url, ha_token)

        def trace_c(*_a, **_k):
            return {
                "success": True,
                "response": {
                    "evidence": [
                        {
                            "run_id": "run-A",
                            "timestamp": {"start": "2026-01-01T01:29:00+00:00", "finish": None},
                            "context": {"id": self.CONTEXT, "parent_id": None, "user_id": None},
                        }
                    ],
                    "requested_utc_window": {
                        "start_utc": self.START,
                        "end_utc": self.END,
                    },
                    "evidence_digest": "sha256:t",
                },
            }

        def ent_c(*_a, **_k):
            return {
                "success": True,
                "evidence": {"entries": [], "excluded_entries": 0, "rejected_rows": 0},
            }

        def ctx_c(*_a, **_k):
            return {
                "success": True,
                "evidence": {
                    "context_membership": "QUALIFIED_BY_REQUEST_SCOPE",
                    "entries": ctx_entries,
                    "excluded_entries": 0,
                },
            }

        with (
            patch(
                "tools.history.make_ha_request", side_effect=_history_and_states(self._history())
            ),
            patch("tools.traces.collect_execution_evidence", side_effect=trace_c),
            patch("tools.logbook_evidence.collect_logbook_entity_events", side_effect=ent_c),
            patch("tools.logbook_evidence.collect_logbook_context_events", side_effect=ctx_c),
        ):
            return json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                    trace_items="automation.gate_open",
                )
            )

    @pytest.mark.asyncio
    async def test_no_echo_state_observation_qualifies_by_request_scope(
        self, mock_mcp, ha_url, ha_token
    ):
        entries = [
            {
                "entity_id": "switch.one",
                "context_id": None,
                "when": "2026-01-01T01:30:00+00:00",
                "state": "on",
                "record_kind": "STATE_OBSERVATION",
                "item_id": "gate_open",
                "run_id": "run-A",
            }
        ]
        data = await self._run(mock_mcp, ha_url, ha_token, entries)

        entry = [e for e in data["causal_timeline"]["entries"] if e["kind"] == "STATE_CHANGE"][0]
        assert entry["causality"] == "CONFIRMED_BY_LOGBOOK_CONTEXT_QUERY"
        assert entry["missing_link_reason"] is None

    @pytest.mark.asyncio
    async def test_truncated_state_collision_stays_unqualified(self, mock_mcp, ha_url, ha_token):
        shared_prefix = "a" * 64
        entries = [
            {
                "entity_id": "switch.one",
                "context_id": None,
                "when": "2026-01-01T01:30:00+00:00",
                "state": shared_prefix + "X",
                "state_truncated": True,
                "record_kind": "STATE_OBSERVATION",
                "item_id": "gate_open",
                "run_id": "run-A",
            }
        ]
        data = await self._run(mock_mcp, ha_url, ha_token, entries)

        entry = [e for e in data["causal_timeline"]["entries"] if e["kind"] == "STATE_CHANGE"][0]
        assert entry["causality"] == "UNPROVEN_TEMPORAL_ADJACENCY"
        assert entry["missing_link_reason"] == "OBSERVATION_STATE_UNQUALIFIED"


class TestAmbiguousRunAttribution:
    """Issue #53: an ambiguous run identity is never a qualified run link."""

    START = "2026-01-01T00:00:00+00:00"
    END = "2026-01-01T02:00:00+00:00"
    CONTEXT = "01ARZ3VekM4Fh9gJb2CmPqXd6S"

    def _history(self):
        return [
            [
                {
                    "entity_id": "switch.one",
                    "state": "on",
                    "last_changed": "2026-01-01T01:30:00+00:00",
                }
            ]
        ]

    async def _run(self, mock_mcp, ha_url, ha_token, entries):
        register_history_tools(mock_mcp, ha_url, ha_token)

        def trace_c(domain, item, run_id, start, end, limit, _url, _token, **kwargs):
            return {
                "success": True,
                "response": {
                    "evidence": [
                        {
                            "run_id": f"run-{item}",
                            "timestamp": {
                                "start": "2026-01-01T01:29:00+00:00",
                                "finish": None,
                            },
                            "context": {
                                "id": self.CONTEXT,
                                "parent_id": None,
                                "user_id": None,
                            },
                        }
                    ],
                    "requested_utc_window": {
                        "start_utc": start.isoformat(),
                        "end_utc": end.isoformat(),
                    },
                    "evidence_digest": "sha256:amb",
                },
            }

        def ent_c(*_a, **_k):
            return {
                "success": True,
                "evidence": {"entries": [], "excluded_entries": 0, "rejected_rows": 0},
            }

        def ctx_c(*_a, **_k):
            return {
                "success": True,
                "evidence": {
                    "context_membership": "QUALIFIED_BY_REQUEST_SCOPE",
                    "entries": entries,
                    "excluded_entries": 0,
                },
            }

        with (
            patch(
                "tools.history.make_ha_request", side_effect=_history_and_states(self._history())
            ),
            patch("tools.traces.collect_execution_evidence", side_effect=trace_c),
            patch("tools.logbook_evidence.collect_logbook_entity_events", side_effect=ent_c),
            patch("tools.logbook_evidence.collect_logbook_context_events", side_effect=ctx_c),
        ):
            return json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                    trace_items="automation.one,automation.two",
                )
            )

    @pytest.mark.asyncio
    async def test_no_echo_row_in_ambiguous_context_keeps_attribution_unknown(
        self, mock_mcp, ha_url, ha_token
    ):
        entries = [
            {
                "entity_id": "switch.one",
                "context_id": None,
                "when": "2026-01-01T01:30:00+00:00",
                "state": "on",
                "record_kind": "STATE_OBSERVATION",
            }
        ]
        data = await self._run(mock_mcp, ha_url, ha_token, entries)
        timeline = data["causal_timeline"]

        assert timeline["positive_links"] == 0
        change = [e for e in timeline["entries"] if e["kind"] == "STATE_CHANGE"][0]
        assert change["causality"] == "UNPROVEN_TEMPORAL_ADJACENCY"
        assert change["missing_link_reason"] == "AMBIGUOUS_CONTEXT_RUN"
        logbook = [e for e in timeline["entries"] if e["kind"] == "LOGBOOK_ENTRY"][0]
        assert logbook["causality"] == "QUALIFIED_CONTEXT_QUERY_SCOPE"
        assert logbook["missing_link_reason"] == "AMBIGUOUS_CONTEXT_RUN"

    @pytest.mark.asyncio
    async def test_unique_context_cannot_rescue_a_row_also_seen_in_an_ambiguous_query(
        self, mock_mcp, ha_url, ha_token
    ):
        ambiguous = self.CONTEXT
        unique = "01ARZ3VekM4Fh9gJb2CmPqXd7T"

        def trace_c(domain, item, run_id, start, end, limit, _url, _token, **kwargs):
            context = ambiguous if item in {"one", "two"} else unique
            return {
                "success": True,
                "response": {
                    "evidence": [
                        {
                            "run_id": f"run-{item}",
                            "timestamp": {
                                "start": "2026-01-01T01:29:00+00:00",
                                "finish": None,
                            },
                            "context": {"id": context, "parent_id": None, "user_id": None},
                        }
                    ],
                    "requested_utc_window": {
                        "start_utc": start.isoformat(),
                        "end_utc": end.isoformat(),
                    },
                    "evidence_digest": "sha256:cross",
                },
            }

        row = {
            "entity_id": "switch.one",
            "context_id": None,
            "when": "2026-01-01T01:30:00+00:00",
            "state": "on",
            "record_kind": "STATE_OBSERVATION",
        }

        def ent_c(*_a, **_k):
            return {
                "success": True,
                "evidence": {"entries": [], "excluded_entries": 0, "rejected_rows": 0},
            }

        def ctx_c(*_a, **_k):
            return {
                "success": True,
                "evidence": {
                    "context_membership": "QUALIFIED_BY_REQUEST_SCOPE",
                    "entries": [dict(row)],
                    "excluded_entries": 0,
                },
            }

        register_history_tools(mock_mcp, ha_url, ha_token)
        with (
            patch(
                "tools.history.make_ha_request",
                side_effect=_history_and_states(self._history()),
            ),
            patch("tools.traces.collect_execution_evidence", side_effect=trace_c),
            patch("tools.logbook_evidence.collect_logbook_entity_events", side_effect=ent_c),
            patch("tools.logbook_evidence.collect_logbook_context_events", side_effect=ctx_c),
        ):
            data = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                    trace_items="automation.one,automation.two,automation.three",
                )
            )

        timeline = data["causal_timeline"]
        assert timeline["positive_links"] == 0
        change = [e for e in timeline["entries"] if e["kind"] == "STATE_CHANGE"][0]
        assert change["causality"] == "UNPROVEN_TEMPORAL_ADJACENCY"
        assert change["missing_link_reason"] == "AMBIGUOUS_CONTEXT_RUN"

    def test_attribution_ambiguity_helper_classifies_unattributable_queries(self):
        from tools.history import _query_attribution_ambiguity

        assert (
            _query_attribution_ambiguity("C", "AMBIGUOUS_CONTEXT_RUN", True)
            == "AMBIGUOUS_CONTEXT_RUN"
        )
        assert _query_attribution_ambiguity("C", {"item_id": "a"}, False) == "UNKNOWN_RUN"
        assert _query_attribution_ambiguity("C", {"item_id": "a"}, True) is None
        assert _query_attribution_ambiguity(None, None, False) == "UNKNOWN_RUN"


class TestContextQueryAccounting:
    """Issue #53: omitted context queries are accounted, never implied complete."""

    START = "2026-01-01T00:00:00+00:00"
    END = "2026-01-01T02:00:00+00:00"

    @pytest.mark.asyncio
    async def test_context_query_limit_reports_requested_eligible_and_omitted(
        self, mock_mcp, ha_url, ha_token
    ):
        calls = []

        def trace_c(domain, item, run_id, start, end, limit, _url, _token, **kwargs):
            return {
                "success": True,
                "response": {
                    "evidence": [
                        {
                            "run_id": f"run-{i}",
                            "timestamp": {
                                "start": f"2026-01-01T01:2{i}:00+00:00",
                                "finish": None,
                            },
                            "context": {
                                "id": f"01ARZ3VekM4Fh9gJb2CmPqXd{i:02d}",
                                "parent_id": None,
                                "user_id": None,
                            },
                        }
                        for i in range(7)
                    ],
                    "requested_utc_window": {
                        "start_utc": start.isoformat(),
                        "end_utc": end.isoformat(),
                    },
                    "evidence_digest": "sha256:seven",
                },
            }

        def ent_c(*_a, **_k):
            return {
                "success": True,
                "evidence": {"entries": [], "excluded_entries": 0, "rejected_rows": 0},
            }

        def ctx_c(_url, _token, start_utc, end_utc, context_id, allowed_entities):
            calls.append(context_id)
            return {
                "success": True,
                "evidence": {
                    "context_membership": "QUALIFIED_BY_REQUEST_SCOPE",
                    "entries": [
                        {
                            "entity_id": "switch.one",
                            "context_id": None,
                            "when": "2026-01-01T01:30:00+00:00",
                            "state": "on",
                            "record_kind": "STATE_OBSERVATION",
                        }
                    ],
                    "excluded_entries": 0,
                },
            }

        register_history_tools(mock_mcp, ha_url, ha_token)
        with (
            patch(
                "tools.history.make_ha_request",
                side_effect=_history_and_states(
                    [
                        [
                            {
                                "entity_id": "switch.one",
                                "state": "on",
                                "last_changed": "2026-01-01T01:30:00+00:00",
                            }
                        ]
                    ]
                ),
            ),
            patch("tools.traces.collect_execution_evidence", side_effect=trace_c),
            patch("tools.logbook_evidence.collect_logbook_entity_events", side_effect=ent_c),
            patch("tools.logbook_evidence.collect_logbook_context_events", side_effect=ctx_c),
        ):
            data = json.loads(
                await mock_mcp._tools["get_recent_state_changes"](
                    entity_ids="switch.one",
                    start_utc=self.START,
                    end_utc=self.END,
                    trace_items="automation.gate_open",
                )
            )

        stats = data["recorder_qualification"]["resource_accounting"]["logbook_context_queries"]
        assert stats["requested"] == 7
        assert stats["eligible"] == 5
        assert stats["omitted_by_limit"] == 2
        assert stats["skipped_due_to_budget"] == 0
        assert len(calls) == 5
        context_sections = [
            section
            for section in data["logbook_evidence"]
            if section.get("provenance") == "CONTEXT_SCOPED_QUERY"
        ]
        assert context_sections
        assert all(section["status"] == "LOGBOOK_PARTIAL" for section in context_sections)
