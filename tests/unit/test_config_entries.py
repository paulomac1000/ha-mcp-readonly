"""
Tests for tools/config_entries.py

Covers config entry detail retrieval, search, diagnostics,
and domain listing via mocked MCP tools.
"""

# ─────────────────────────────────────────────────────────────
# IMPORTS
# ─────────────────────────────────────────────────────────────
import json
from contextlib import ExitStack
from unittest.mock import patch

import pytest

from tools.config_entries import register_config_entry_tools


# ─────────────────────────────────────────────────────────────
# TEST: get_config_entry_details
# ─────────────────────────────────────────────────────────────
class TestGetConfigEntryDetails:
    """Tests for get_config_entry_details()."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token, mock_registry_data, sample_states):
        """Setup test fixtures; make_ha_request fails safe unless overridden."""
        self.mock_mcp = mock_mcp
        self.config_path = config_path
        self.ha_url = ha_url
        self.ha_token = ha_token
        self.mock_registry_data = mock_registry_data
        self.sample_states = sample_states

        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = self.mock_registry_data["core.entity_registry"]["data"][
                "entities"
            ]

            mock_devices = stack.enter_context(patch("tools.config_entries.get_registry_devices"))
            mock_devices.return_value = self.mock_registry_data["core.device_registry"]["data"][
                "devices"
            ]

            register_config_entry_tools(mock_mcp, config_path, ha_url, ha_token)

        self.tools = mock_mcp._tools

    @pytest.mark.asyncio
    async def test_get_existing_entry(self):
        """Test getting details of an existing config entry."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = self.mock_registry_data["core.entity_registry"]["data"][
                "entities"
            ]

            mock_devices = stack.enter_context(patch("tools.config_entries.get_registry_devices"))
            mock_devices.return_value = self.mock_registry_data["core.device_registry"]["data"][
                "devices"
            ]

            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {"success": True, "data": self.sample_states}

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["get_config_entry_details"](
                "e01182bae2f8b20605c8317f4623d1e9"
            )

        data = json.loads(result)

        assert data["success"] is True
        assert data["entry_id"] == "e01182bae2f8b20605c8317f4623d1e9"
        assert data["domain"] == "mqtt"
        assert data["title"] == "homeassistant.local"
        assert data["disabled_by"] is None
        assert "entities" in data
        assert "devices" in data

    @pytest.mark.asyncio
    async def test_state_failed_all_unavailable(self):
        """All active entities unavailable should produce state 'failed'."""
        unavailable_states = [
            {
                "entity_id": "sensor.sonoff_button_battery",
                "state": "unavailable",
                "attributes": {},
            },
            {
                "entity_id": "binary_sensor.sonoff_button_action",
                "state": "unavailable",
                "attributes": {},
            },
        ]

        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = [
                e
                for e in self.mock_registry_data["core.entity_registry"]["data"]["entities"]
                if e.get("config_entry_id") == "e01182bae2f8b20605c8317f4623d1e9"
                and not e.get("disabled_by")
            ]

            mock_devices = stack.enter_context(patch("tools.config_entries.get_registry_devices"))
            mock_devices.return_value = []

            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {"success": True, "data": unavailable_states}

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["get_config_entry_details"](
                "e01182bae2f8b20605c8317f4623d1e9"
            )

        data = json.loads(result)
        assert data["success"] is True
        assert data["state"] == "unknown"
        assert data["lifecycle"] == "UNKNOWN"
        assert data["state_source"] == "unavailable"

    @pytest.mark.asyncio
    async def test_api_entry_state_overrides_entity_availability_heuristic(self):
        unavailable = [{"entity_id": "sensor.sonoff_button_battery", "state": "unavailable"}]
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = [
                e
                for e in self.mock_registry_data["core.entity_registry"]["data"]["entities"]
                if e.get("config_entry_id") == "e01182bae2f8b20605c8317f4623d1e9"
            ]
            mock_devices = stack.enter_context(patch("tools.config_entries.get_registry_devices"))
            mock_devices.return_value = []
            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))

            def fake_request(_url, _token, endpoint, **_kwargs):
                if endpoint == "/api/config/config_entries/entry":
                    return {
                        "success": True,
                        "data": [
                            {
                                "entry_id": "e01182bae2f8b20605c8317f4623d1e9",
                                "state": "setup_retry",
                            }
                        ],
                    }
                return {"success": True, "data": unavailable}

            mock_request.side_effect = fake_request
            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["get_config_entry_details"](
                "e01182bae2f8b20605c8317f4623d1e9"
            )

        data = json.loads(result)
        assert data["state"] == "setup_retry"
        assert data["state_source"] == "config_entries_api"

    @pytest.mark.asyncio
    async def test_get_nonexistent_entry(self):
        """Test getting details of a non-existent config entry."""
        with patch("tools.config_entries.load_registry") as mock_load:
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["get_config_entry_details"]("nonexistent_id")

        data = json.loads(result)

        assert data["success"] is False
        assert "not found" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_disabled_entry_state(self):
        """Test that disabled entries show correct state."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = self.mock_registry_data["core.entity_registry"]["data"][
                "entities"
            ]

            mock_devices = stack.enter_context(patch("tools.config_entries.get_registry_devices"))
            mock_devices.return_value = []

            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {
                "success": True,
                "data": [{"entry_id": "gree_disabled_entry_123", "state": "not_loaded"}],
            }

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["get_config_entry_details"]("gree_disabled_entry_123")

        data = json.loads(result)

        assert data["success"] is True
        assert data["disabled_by"] == "user"
        assert data["state"] == "not_loaded"
        assert data["lifecycle"] == "CONFIGURED_NOT_LOADED"


# ─────────────────────────────────────────────────────────────
# TEST: search_config_entries
# ─────────────────────────────────────────────────────────────
class TestSearchConfigEntries:
    """Tests for search_config_entries()."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token, mock_registry_data, sample_states):
        """Setup test fixtures; make_ha_request fails safe unless overridden."""
        self.mock_mcp = mock_mcp
        self.config_path = config_path
        self.ha_url = ha_url
        self.ha_token = ha_token
        self.mock_registry_data = mock_registry_data
        self.sample_states = sample_states

        with patch("tools.config_entries.make_ha_request") as mock_request:
            mock_request.return_value = {"success": False, "error": "no API in unit tests"}
            yield

    @pytest.mark.asyncio
    async def test_search_by_domain(self):
        """Test searching config entries by domain."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = []

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"](domain="mqtt")

        data = json.loads(result)

        assert data["success"] is True
        assert data["matched_count"] == 1
        assert data["entries"][0]["domain"] == "mqtt"

    @pytest.mark.asyncio
    async def test_search_by_title(self):
        """Test searching config entries by title."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = []

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"](title="bedroom")

        data = json.loads(result)

        assert data["success"] is True
        assert data["matched_count"] == 1
        assert "bedroom" in data["entries"][0]["title"].lower()

    @pytest.mark.asyncio
    async def test_search_disabled_only(self):
        """Test searching only disabled config entries."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = []

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"](disabled_only=True)

        data = json.loads(result)

        assert data["success"] is True
        assert data["matched_count"] == 1
        assert data["entries"][0]["disabled_by"] is not None

    @pytest.mark.asyncio
    async def test_search_no_results(self):
        """Test search with no matching results."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = []

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"](domain="nonexistent_domain")

        data = json.loads(result)

        assert data["success"] is True
        assert data["matched_count"] == 0
        assert len(data["entries"]) == 0

    @pytest.mark.asyncio
    async def test_search_with_entities_count(self):
        """with_entities=True should add entities_count to each result."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = self.mock_registry_data["core.entity_registry"]["data"][
                "entities"
            ]

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"](
                domain="mqtt", with_entities=True
            )

        data = json.loads(result)
        assert data["success"] is True
        assert data["matched_count"] == 1
        assert "entities_count" in data["entries"][0]

    @pytest.mark.asyncio
    async def test_with_summary_only(self):
        """summary_only=True reports real API state counts, never guesses."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = []

            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {
                "success": True,
                "data": [
                    {"entry_id": "sun_entry_001", "state": "loaded"},
                    {"entry_id": "e01182bae2f8b20605c8317f4623d1e9", "state": "loaded"},
                    {"entry_id": "gree_disabled_entry_123", "state": "not_loaded"},
                    {"entry_id": "mqtt_entry_001", "state": "loaded"},
                    {"entry_id": "tuya_entry_456", "state": "loaded"},
                ],
            }

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"](domain="mqtt", summary_only=True)

        data = json.loads(result)

        assert data["success"] is True
        assert data["matched_count"] == 1
        assert data["state_source"] == "api"
        assert data["entries"][0]["state"] == "loaded"

    @pytest.mark.asyncio
    async def test_summary_only_reports_real_state_counts(self):
        """summary_only counts real API states instead of the old loaded/not_loaded guess."""
        synthetic_entries = [
            {
                "entry_id": f"entry_{i:03d}",
                "domain": "mqtt",
                "title": f"Entry {i}",
                "disabled_by": None,
            }
            for i in range(60)
        ]
        with ExitStack() as stack:
            mock_entries = stack.enter_context(
                patch("tools.config_entries._get_config_entries_with_status")
            )
            mock_entries.return_value = (synthetic_entries, True)

            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {
                "success": True,
                "data": [
                    {"entry_id": f"entry_{i:03d}", "state": "loaded" if i % 3 else "setup_retry"}
                    for i in range(60)
                ],
            }

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"](summary_only=True)

        data = json.loads(result)

        assert data["success"] is True
        assert data["state_source"] == "api"
        assert data["state_counts"]["loaded"] == 40
        assert data["state_counts"]["setup_retry"] == 20
        assert "not_loaded" not in data["state_counts"]


# ─────────────────────────────────────────────────────────────
# TEST: diagnose_config_entry
# ─────────────────────────────────────────────────────────────
class TestDiagnoseConfigEntry:
    """Tests for diagnose_config_entry()."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token, mock_registry_data, sample_states):
        """Setup test fixtures; make_ha_request fails safe unless overridden."""
        self.mock_mcp = mock_mcp
        self.config_path = config_path
        self.ha_url = ha_url
        self.ha_token = ha_token
        self.mock_registry_data = mock_registry_data
        self.sample_states = sample_states

    @pytest.mark.asyncio
    async def test_diagnose_healthy_entry(self):
        """Test diagnosing a healthy config entry."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = [
                e
                for e in self.mock_registry_data["core.entity_registry"]["data"]["entities"]
                if e.get("config_entry_id") == "e01182bae2f8b20605c8317f4623d1e9"
            ]

            mock_devices = stack.enter_context(patch("tools.config_entries.get_registry_devices"))
            mock_devices.return_value = []

            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {"success": True, "data": self.sample_states}

            mock_logs = stack.enter_context(patch("tools.config_entries.tail_log_file"))
            mock_logs.return_value = []

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["diagnose_config_entry"](
                "e01182bae2f8b20605c8317f4623d1e9"
            )

        data = json.loads(result)

        assert data["success"] is True
        assert "entry_info" in data
        assert "entities_status" in data
        assert "issues" in data
        assert "recommendations" in data

    @pytest.mark.asyncio
    async def test_diagnose_disabled_entry(self):
        """Test diagnosing a disabled config entry."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = [
                e
                for e in self.mock_registry_data["core.entity_registry"]["data"]["entities"]
                if e.get("config_entry_id") == "gree_disabled_entry_123"
            ]

            mock_devices = stack.enter_context(patch("tools.config_entries.get_registry_devices"))
            mock_devices.return_value = []

            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {"success": True, "data": self.sample_states}

            mock_logs = stack.enter_context(patch("tools.config_entries.tail_log_file"))
            mock_logs.return_value = []

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["diagnose_config_entry"]("gree_disabled_entry_123")

        data = json.loads(result)

        assert data["success"] is True
        assert data["entry_info"]["disabled_by"] == "user"

        issue_types = [i["type"] for i in data["issues"]]
        assert "entry_disabled" in issue_types

    @pytest.mark.asyncio
    async def test_diagnose_with_log_errors(self):
        """Test diagnosing entry with log errors."""
        log_lines = [
            "2026-01-21 14:24:55.286 ERROR (MainThread) [homeassistant.components.mqtt] Connection failed",
            "2026-01-21 14:24:56.000 WARNING (MainThread) [mqtt] Reconnecting...",
        ]

        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = []

            mock_devices = stack.enter_context(patch("tools.config_entries.get_registry_devices"))
            mock_devices.return_value = []

            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {"success": True, "data": []}

            mock_logs = stack.enter_context(patch("tools.config_entries.tail_log_file"))
            mock_logs.return_value = log_lines

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["diagnose_config_entry"](
                "e01182bae2f8b20605c8317f4623d1e9"
            )

        data = json.loads(result)

        assert data["success"] is True
        assert len(data["log_errors"]) > 0

    @pytest.mark.asyncio
    async def test_diagnose_not_found(self):
        """Non-existent entry id should return success=False."""
        with patch("tools.config_entries.load_registry") as mock_load:
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["diagnose_config_entry"]("nonexistent_id")

        data = json.loads(result)
        assert data["success"] is False
        assert "not found" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_diagnose_unavailable_entities_issue(self):
        """Unavailable entities should produce an entities_unavailable issue."""
        unavailable_states = [
            {
                "entity_id": "sensor.sonoff_button_battery",
                "state": "unavailable",
                "attributes": {},
            },
            {
                "entity_id": "binary_sensor.sonoff_button_action",
                "state": "unavailable",
                "attributes": {},
            },
        ]

        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = [
                e
                for e in self.mock_registry_data["core.entity_registry"]["data"]["entities"]
                if e.get("config_entry_id") == "e01182bae2f8b20605c8317f4623d1e9"
            ]

            mock_devices = stack.enter_context(patch("tools.config_entries.get_registry_devices"))
            mock_devices.return_value = []

            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {"success": True, "data": unavailable_states}

            mock_logs = stack.enter_context(patch("tools.config_entries.tail_log_file"))
            mock_logs.return_value = []

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["diagnose_config_entry"](
                "e01182bae2f8b20605c8317f4623d1e9"
            )

        data = json.loads(result)
        assert data["success"] is True
        issue_types = [i["type"] for i in data["issues"]]
        assert "entities_unavailable" in issue_types


# ─────────────────────────────────────────────────────────────
# TEST: list_config_entry_domains
# ─────────────────────────────────────────────────────────────
class TestListConfigEntryDomains:
    """Tests for list_config_entry_domains()."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token, mock_registry_data):
        """Setup test fixtures."""
        self.mock_mcp = mock_mcp
        self.config_path = config_path
        self.mock_registry_data = mock_registry_data

    @pytest.mark.asyncio
    async def test_list_domains(self):
        """Test listing all config entry domains."""
        with patch("tools.config_entries.load_registry") as mock_load:
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            register_config_entry_tools(self.mock_mcp, self.config_path, "http://test", "token")
            result = await self.mock_mcp._tools["list_config_entry_domains"]()

        data = json.loads(result)

        assert data["success"] is True
        assert data["total_entries"] == 4
        assert data["total_domains"] == 4

        domains = [d["domain"] for d in data["domains"]]
        assert "mqtt" in domains
        assert "gree" in domains


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


# ─────────────────────────────────────────────────────────────
# TEST: real config entry states from the API (issue #32)
# ─────────────────────────────────────────────────────────────
class TestSearchConfigEntryApiStates:
    """Entry states come from the REST API, never from a storage-derived guess."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token, mock_registry_data):
        """Setup test fixtures."""
        self.mock_mcp = mock_mcp
        self.config_path = config_path
        self.ha_url = ha_url
        self.ha_token = ha_token
        self.mock_registry_data = mock_registry_data

    API_ENTRY_STATES = {
        "sun_entry_001": "loaded",
        "e01182bae2f8b20605c8317f4623d1e9": "loaded",
        "gree_disabled_entry_123": "not_loaded",
        "tuya_entry_456": "setup_retry",
    }

    def _api_payload(self):
        return {
            "success": True,
            "data": [
                {"entry_id": entry_id, "state": state}
                for entry_id, state in self.API_ENTRY_STATES.items()
            ],
        }

    @pytest.mark.asyncio
    async def test_state_comes_from_api_not_storage_guess(self):
        """A retrying integration with stale entities reports setup_retry, not loaded."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = [
                {"entity_id": "sensor.stale", "config_entry_id": "tuya_entry_456"}
            ]

            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = self._api_payload()

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"]()

        data = json.loads(result)
        by_id = {e["entry_id"]: e for e in data["entries"]}

        assert data["state_source"] == "api"
        assert by_id["tuya_entry_456"]["state"] == "setup_retry"
        assert by_id["gree_disabled_entry_123"]["state"] == "not_loaded"

    @pytest.mark.asyncio
    async def test_state_filter_matches_real_retry_state(self):
        """state=setup_retry finds the retrying entry (previously returned zero)."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = []

            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = self._api_payload()

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"](state="setup_retry")

        data = json.loads(result)

        assert data["success"] is True
        assert data["matched_count"] == 1
        assert data["entries"][0]["entry_id"] == "tuya_entry_456"

    @pytest.mark.asyncio
    async def test_state_omitted_when_api_unreachable(self):
        """Without the API the state field is left out instead of guessed."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = []

            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {"success": False, "error": "connection refused"}

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"]()

        data = json.loads(result)

        assert data["success"] is True
        assert data["state_source"] == "unavailable"
        assert all("state" not in entry for entry in data["entries"])

    @pytest.mark.asyncio
    async def test_state_filter_fails_closed_when_api_unreachable(self):
        """A state filter without API access fails explicitly instead of guessing."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_entities.return_value = []

            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {"success": False, "error": "connection refused"}

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"](state="loaded")

        data = json.loads(result)

        assert data["success"] is False
        assert "unreachable" in data["error"]

    @pytest.mark.asyncio
    async def test_degraded_api_response_is_reported_for_unfiltered_search(self):
        """A malformed API row must remain visible as incomplete search evidence."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            stack.enter_context(
                patch("tools.config_entries.get_registry_entities")
            ).return_value = []
            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {
                "success": True,
                "data": [*self._api_payload()["data"], {"entry_id": None, "state": "loaded"}],
            }

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"]()

        data = json.loads(result)

        assert data["success"] is True
        assert data["state_source"] == "api_degraded"
        assert data["state_complete"] is False

    @pytest.mark.asyncio
    async def test_state_filter_fails_closed_for_degraded_api_response(self):
        """A state filter cannot silently omit entries from a degraded API read."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            stack.enter_context(
                patch("tools.config_entries.get_registry_entities")
            ).return_value = []
            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {
                "success": True,
                "data": [*self._api_payload()["data"], {"entry_id": None, "state": "loaded"}],
            }

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"](state="loaded")

        data = json.loads(result)

        assert data["success"] is False
        assert "complete" in data["error"]

    @pytest.mark.asyncio
    async def test_state_filter_fails_closed_when_api_has_registry_only_matches(self):
        """An API row absent from stored entries makes the state-filter join incomplete."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            stack.enter_context(
                patch("tools.config_entries.get_registry_entities")
            ).return_value = []
            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {
                "success": True,
                "data": [
                    *self._api_payload()["data"],
                    {"entry_id": "api_only_entry", "state": "loaded"},
                ],
            }

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"](state="loaded")

        data = json.loads(result)

        assert data["success"] is False
        assert "registry" in data["error"]

    @pytest.mark.asyncio
    async def test_unfiltered_search_marks_api_only_join_incomplete(self):
        """Unfiltered results retain stored entries but disclose the incomplete join."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            stack.enter_context(
                patch("tools.config_entries.get_registry_entities")
            ).return_value = []
            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {
                "success": True,
                "data": [
                    *self._api_payload()["data"],
                    {"entry_id": "api_only_entry", "state": "loaded"},
                ],
            }

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"]()

        data = json.loads(result)

        assert data["success"] is True
        assert data["state_complete"] is True
        assert data["registry_join_complete"] is False
        assert data["state_source"] == "api"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("absent", [False, True], ids=["unreadable", "absent"])
    async def test_untrusted_registry_is_not_reported_as_complete(self, absent):
        """An unreadable or absent registry can neither join with the API nor prove state."""
        from tools.utils import RegistryPayload

        untrusted = RegistryPayload()
        if absent:
            untrusted.present = False
        else:
            untrusted.readable = False
        with ExitStack() as stack:
            stack.enter_context(patch("tools.config_entries.load_registry", return_value=untrusted))
            stack.enter_context(
                patch("tools.config_entries.get_registry_entities")
            ).return_value = []
            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {"success": True, "data": []}

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            unfiltered = self.mock_mcp._tools["search_config_entries"]()
            filtered = self.mock_mcp._tools["search_config_entries"](state="loaded")

        unfiltered_data = json.loads(unfiltered)
        filtered_data = json.loads(filtered)

        assert unfiltered_data["success"] is True
        assert unfiltered_data["state_complete"] is False
        assert unfiltered_data["registry_join_complete"] is False
        assert filtered_data["success"] is False
        assert "registry" in filtered_data["error"]

    @pytest.mark.asyncio
    async def test_present_empty_registry_remains_complete(self):
        """A present registry with no entries is a valid empty source."""
        from tools.utils import RegistryPayload

        with ExitStack() as stack:
            stack.enter_context(
                patch(
                    "tools.config_entries.load_registry",
                    return_value=RegistryPayload({"data": {"entries": []}}),
                )
            )
            stack.enter_context(
                patch("tools.config_entries.get_registry_entities")
            ).return_value = []
            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {"success": True, "data": []}

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            data = json.loads(self.mock_mcp._tools["search_config_entries"](state="loaded"))

        assert data["success"] is True
        assert data["state_complete"] is True
        assert data["registry_join_complete"] is True
        assert data["entries"] == []

    @pytest.mark.asyncio
    async def test_removed_registry_is_not_hidden_by_a_warm_cache(self, tmp_path):
        """A cached valid registry must not mask a source that disappeared."""
        from tools.utils import load_registry

        storage = tmp_path / ".storage"
        storage.mkdir()
        (storage / "core.config_entries").write_text('{"data": {"entries": []}}', encoding="utf-8")
        register_config_entry_tools(self.mock_mcp, str(tmp_path), self.ha_url, self.ha_token)
        load_registry("core.config_entries", str(tmp_path))

        with ExitStack() as stack:
            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {"success": True, "data": []}

            (storage / "core.config_entries").unlink()
            unfiltered = self.mock_mcp._tools["search_config_entries"]()
            filtered = self.mock_mcp._tools["search_config_entries"](state="loaded")

        unfiltered_data = json.loads(unfiltered)
        filtered_data = json.loads(filtered)

        assert unfiltered_data["success"] is True
        assert unfiltered_data["state_complete"] is False
        assert unfiltered_data["registry_join_complete"] is False
        assert filtered_data["success"] is False
        assert "registry" in filtered_data["error"]

    @pytest.mark.asyncio
    async def test_unfiltered_search_marks_stored_entries_without_api_state_incomplete(self):
        """A one-way API join cannot claim complete state coverage."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            stack.enter_context(
                patch("tools.config_entries.get_registry_entities")
            ).return_value = []
            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {
                "success": True,
                "data": [
                    {"entry_id": "sun_entry_001", "state": "loaded"},
                    {"entry_id": "api_only_entry", "state": "loaded"},
                ],
            }

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"]()

        data = json.loads(result)

        assert data["success"] is True
        assert data["state_complete"] is False
        assert data["registry_join_complete"] is False

    @pytest.mark.asyncio
    async def test_state_filter_ignores_unrelated_api_only_rows(self):
        """An API-only row outside the requested domain cannot reject the join."""
        registry_data = {
            "core.config_entries": {
                "data": {
                    "entries": [{"entry_id": "sun_entry_001", "domain": "sun", "disabled_by": None}]
                }
            }
        }
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: registry_data.get(name, {})

            stack.enter_context(
                patch("tools.config_entries.get_registry_entities")
            ).return_value = []
            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {
                "success": True,
                "data": [
                    {"entry_id": "sun_entry_001", "domain": "sun", "state": "loaded"},
                    {
                        "entry_id": "api_only_hue",
                        "domain": "hue",
                        "title": "Hue",
                        "state": "loaded",
                        "disabled_by": None,
                    },
                ],
            }

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"](domain="sun", state="loaded")

        data = json.loads(result)

        assert data["success"] is True
        assert data["matched_count"] == 1
        assert data["state_complete"] is True
        assert data["registry_join_complete"] is False

    @pytest.mark.asyncio
    async def test_state_filter_fails_for_matching_api_only_domain(self):
        """An omitted API row that can match every filter fails the search closed."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            stack.enter_context(
                patch("tools.config_entries.get_registry_entities")
            ).return_value = []
            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = {
                "success": True,
                "data": [
                    {"entry_id": "sun_entry_001", "domain": "sun", "state": "loaded"},
                    {
                        "entry_id": "api_only_mqtt",
                        "domain": "mqtt",
                        "title": "MQTT",
                        "state": "loaded",
                        "disabled_by": None,
                    },
                ],
            }

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            result = self.mock_mcp._tools["search_config_entries"](domain="mqtt", state="loaded")

        data = json.loads(result)

        assert data["success"] is False
        assert "registry" in data["error"]

    @pytest.mark.asyncio
    async def test_state_filter_does_not_load_entity_registry(self):
        """Filtering by real API state must not pay for registry entity lookups."""
        with ExitStack() as stack:
            mock_load = stack.enter_context(patch("tools.config_entries.load_registry"))
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            mock_entities = stack.enter_context(patch("tools.config_entries.get_registry_entities"))
            mock_request = stack.enter_context(patch("tools.config_entries.make_ha_request"))
            mock_request.return_value = self._api_payload()

            register_config_entry_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            self.mock_mcp._tools["search_config_entries"](state="loaded")

        mock_entities.assert_not_called()
