"""
Tests for tools/utils.py
"""

import json
import os
import socket
from unittest.mock import MagicMock, Mock, patch

import pytest

from tests.fixtures import ENTITY_ID_LIGHT
from tools.utils import make_ha_request


def _posix_root() -> bool:
    """Return whether this process runs as root on a platform that exposes it.

    ``os.geteuid`` does not exist on every platform, so the ownership test is
    skipped off POSIX instead of failing at collection time.
    """
    geteuid = getattr(os, "geteuid", None)
    return geteuid is not None and geteuid() == 0


class TestMakeHaRequest:
    """Tests for make_ha_request function."""

    @patch("tools.utils.requests")
    def test_successful_get_request(self, mock_requests):
        from tools.utils import make_ha_request

        mock_session = MagicMock()
        mock_requests.Session.return_value = mock_session
        mock_response = Mock()
        mock_response.json.return_value = {"test": "data"}
        mock_response.raise_for_status = Mock()
        mock_session.get.return_value = mock_response

        result = make_ha_request("http://localhost:8123", "test_token", "/api/states")

        assert result["success"] is True
        assert result["data"] == {"test": "data"}
        assert mock_session.trust_env is False

    @patch("tools.utils.requests")
    def test_successful_post_request(self, mock_requests):
        from tools.utils import make_ha_request

        mock_session = MagicMock()
        mock_requests.Session.return_value = mock_session
        mock_response = Mock()
        mock_response.json.return_value = {"state": "on"}
        mock_response.raise_for_status = Mock()
        mock_session.post.return_value = mock_response

        result = make_ha_request(
            "http://localhost:8123",
            "test_token",
            "/api/states/light.test",
            method="POST",
            data={"state": "on"},
        )

        assert result["success"] is True
        mock_session.post.assert_called_once()
        mock_session.get.assert_not_called()

    @patch("tools.utils.requests")
    def test_non_json_response_returns_text(self, mock_requests):
        from tools.utils import make_ha_request

        mock_session = MagicMock()
        mock_requests.Session.return_value = mock_session
        mock_response = Mock()
        mock_response.json.side_effect = ValueError("not JSON")
        mock_response.text = "OK"
        mock_response.raise_for_status = Mock()
        mock_session.get.return_value = mock_response

        result = make_ha_request("http://localhost:8123", "tok", "/api/ping")

        assert result["success"] is True
        assert result["data"] == "OK"

    @patch("tools.utils.requests.Session")
    def test_supervisor_logs_without_charset_decode_utf8(self, session_factory):
        """Supervisor sends valid UTF-8 bytes but Requests assumes Latin-1."""
        from requests import Response

        response = Response()
        response.status_code = 200
        response.headers["Content-Type"] = "text/plain"
        response.encoding = "ISO-8859-1"  # Requests' text/plain default
        response._content = "MVM belépés sikertelen".encode()
        session_factory.return_value.get.return_value = response

        result = make_ha_request("http://localhost:8123", "tok", "/api/hassio/core/logs")

        assert result["success"] is True
        assert result["data"] == "MVM belépés sikertelen"
        assert "belÃ©pÃ©s" not in result["data"]

    @patch("tools.utils.requests.Session")
    def test_explicit_legacy_charset_is_preserved(self, session_factory):
        """Explicit encodings on other endpoints and proxy logs take precedence."""
        from requests import Response

        response = Response()
        response.status_code = 200
        response.headers["Content-Type"] = "text/plain; charset=iso-8859-1"
        response.encoding = "ISO-8859-1"
        response._content = b"caf\xe9"
        session_factory.return_value.get.return_value = response

        result = make_ha_request("http://localhost:8123", "tok", "/api/hassio/core/logs")
        assert result["success"] is True
        assert result["data"] == "café"

    @patch("tools.utils.requests.Session")
    def test_supervisor_declared_charset_wins_over_requests_default(self, session_factory):
        """Parsed charset and raw-byte decoding must agree."""
        from requests import Response

        response = Response()
        response.status_code = 200
        response.headers["Content-Type"] = (
            'text/plain; charset=utf-8; note="x;charset=iso-8859-1;y"'
        )
        response.encoding = "ISO-8859-1"
        response._content = "café".encode()
        session_factory.return_value.get.return_value = response

        result = make_ha_request("http://localhost:8123", "tok", "/api/hassio/core/logs")

        assert result == {"success": True, "data": "café"}

    @patch("tools.utils.requests.Session")
    def test_supervisor_mime_charset_star_is_honored(self, session_factory):
        """An RFC2231 charset* declaration must decode with that charset."""
        from requests import Response

        response = Response()
        response.status_code = 200
        response.headers["Content-Type"] = "text/plain; charset*=us-ascii''windows-1252"
        response.encoding = "ISO-8859-1"
        response._content = b"\x80"
        session_factory.return_value.get.return_value = response

        result = make_ha_request("http://localhost:8123", "tok", "/api/hassio/core/logs")

        assert result == {"success": True, "data": "€"}

    @patch("tools.utils.requests.Session")
    def test_supervisor_invalid_utf8_uses_existing_text_fallback(self, session_factory):
        """Do not fail a log read for a legacy byte sequence that is not UTF-8."""
        from requests import Response

        response = Response()
        response.status_code = 200
        response.headers["Content-Type"] = "text/plain"
        response.encoding = "ISO-8859-1"
        response._content = b"non-utf8-\xff"
        session_factory.return_value.get.return_value = response

        result = make_ha_request("http://localhost:8123", "tok", "/api/hassio/core/logs")
        assert result["success"] is True
        assert result["data"] == "non-utf8-ÿ"

    @pytest.mark.parametrize(
        ("endpoint", "content_type", "expected"),
        [
            ("/api/hassio/core/logs?lines=8", 'text/plain; note="charset=utf-8"', "café"),
            ("/api/hassio/core/logs/boots/-1", "text/plain", "café"),
            ("/api/hassio/core/logs/boots/-1", 'text/plain; ChArSeT = "iso-8859-1"', "cafÃ©"),
            ("/api/hassio/core/logs_other", "text/plain", "cafÃ©"),
            ("/api/error_log", "text/plain", "cafÃ©"),
        ],
    )
    @patch("tools.utils.requests.Session")
    def test_utf8_default_is_limited_to_supervisor_logs_without_charset(
        self, session_factory: MagicMock, endpoint: str, content_type: str, expected: str
    ) -> None:
        from requests import Response, utils

        response = Response()
        response.status_code = 200
        response.headers["Content-Type"] = content_type
        response.encoding = utils.get_encoding_from_headers(response.headers)
        response._content = b"caf\xc3\xa9"
        session_factory.return_value.get.return_value = response

        result = make_ha_request("http://127.0.0.1:8123", "tok", endpoint)

        assert result == {"success": True, "data": expected}

    @patch("tools.utils.requests")
    def test_failed_request_with_retry(self, mock_requests):
        import requests

        from tools.utils import make_ha_request

        mock_requests.exceptions = requests.exceptions
        mock_session = MagicMock()
        mock_requests.Session.return_value = mock_session
        mock_session.get.side_effect = requests.exceptions.ConnectionError("Test error")

        result = make_ha_request(
            "http://localhost:8123",
            "test_token",
            "/api/states",
            retries=2,
            backoff=0.01,
        )

        assert result["success"] is False
        assert "Test error" in result["error"]
        assert mock_session.get.call_count == 2


class TestRegistryLoading:
    """Tests for registry loading functions."""

    def test_load_registry_success(self):
        from tools.utils import invalidate_registry_cache, load_registry

        invalidate_registry_cache()

        with patch("tools.utils.Path") as mock_path_class:
            mock_path = MagicMock()
            mock_path_class.return_value = mock_path
            mock_path.__truediv__ = MagicMock(return_value=mock_path)
            mock_path.exists.return_value = True

            with patch("builtins.open", create=True) as mock_open:
                mock_file = MagicMock()
                mock_file.__enter__ = MagicMock(return_value=mock_file)
                mock_file.__exit__ = MagicMock(return_value=False)
                mock_open.return_value = mock_file

                with patch("json.load", return_value={"data": {"entities": []}}):
                    result = load_registry("core.entity_registry", "/config", use_cache=False)

        assert result == {"data": {"entities": []}}

    def test_load_registry_file_not_found(self, tmp_path):
        from tools.utils import invalidate_registry_cache, load_registry

        invalidate_registry_cache()

        result = load_registry("nonexistent", str(tmp_path), use_cache=False)

        assert result == {}
        assert result.present is False
        assert result.readable is True

    def test_load_registry_blocked_returns_empty(self):
        """Blocked registries (auth, onboarding) must silently return {}."""
        from tools.utils import BLOCKED_REGISTRIES, load_registry

        for blocked in BLOCKED_REGISTRIES:
            result = load_registry(blocked, "/config")
            assert result == {}, f"Expected {{}} for blocked registry '{blocked}'"

    def test_load_registry_cache_hit(self):
        """Second call with same key should return cached data without re-reading."""
        from tools.utils import invalidate_registry_cache, load_registry

        invalidate_registry_cache()

        payload = {"data": {"entities": [{"entity_id": "sensor.x"}]}}

        with patch("tools.utils.Path") as mock_path_class:
            mock_path = MagicMock()
            mock_path_class.return_value = mock_path
            mock_path.__truediv__ = MagicMock(return_value=mock_path)
            mock_path.exists.return_value = True
            with patch("builtins.open", create=True) as mock_open_fn:
                mock_file = MagicMock()
                mock_file.__enter__ = MagicMock(return_value=mock_file)
                mock_file.__exit__ = MagicMock(return_value=False)
                mock_open_fn.return_value = mock_file
                with patch("json.load", return_value=payload):
                    load_registry("core.entity_registry", "/config", use_cache=True)
                    result2 = load_registry("core.entity_registry", "/config", use_cache=True)
                    assert mock_open_fn.call_count == 1  # file opened only once
        assert result2 == payload

    def test_invalidate_registry_cache_selective(self):
        """invalidate_registry_cache(registry_name=...) removes only matching keys."""
        from tools.utils import (
            _REGISTRY_CACHE,
            invalidate_registry_cache,
            load_registry,
        )

        invalidate_registry_cache()

        payload = {"data": {}}
        with patch("tools.utils.Path") as mock_path_class:
            mock_path = MagicMock()
            mock_path_class.return_value = mock_path
            mock_path.__truediv__ = MagicMock(return_value=mock_path)
            mock_path.exists.return_value = True
            with patch("builtins.open", create=True) as mock_open_fn:
                mock_file = MagicMock()
                mock_file.__enter__ = MagicMock(return_value=mock_file)
                mock_file.__exit__ = MagicMock(return_value=False)
                mock_open_fn.return_value = mock_file
                with patch("json.load", return_value=payload):
                    load_registry("core.entity_registry", "/config")
                    load_registry("core.device_registry", "/config")

        invalidate_registry_cache(registry_name="core.entity_registry")
        remaining = list(_REGISTRY_CACHE.keys())
        assert not any("core.entity_registry" in k for k in remaining)
        assert any("core.device_registry" in k for k in remaining)


class TestHelperFunctions:
    """Tests for helper functions."""

    def test_get_best_name_entity(self):
        from tools.utils import get_best_name

        entity = {
            "name": "Custom Name",
            "original_name": "Original",
            "entity_id": "sensor.test",
        }
        assert get_best_name(entity, "entity") == "Custom Name"

        entity = {"original_name": "Original", "entity_id": "sensor.test"}
        assert get_best_name(entity, "entity") == "Original"

        entity = {"entity_id": "sensor.test"}
        assert get_best_name(entity, "entity") == "sensor.test"

    def test_get_best_name_device(self):
        from tools.utils import get_best_name

        device = {"name_by_user": "User Name", "name": "Default"}
        assert get_best_name(device, "device") == "User Name"

        device = {"name": "Default"}
        assert get_best_name(device, "device") == "Default"

    def test_resolve_area_id_from_entity(self):
        from tools.utils import resolve_area_id

        entity = {"area_id": "living_room", "device_id": "dev1"}
        device_map = {"dev1": {"area_id": "bedroom"}}

        assert resolve_area_id(entity, device_map) == "living_room"

    def test_resolve_area_id_from_device(self):
        from tools.utils import resolve_area_id

        entity = {"device_id": "dev1"}
        device_map = {"dev1": {"area_id": "bedroom"}}

        assert resolve_area_id(entity, device_map) == "bedroom"

    def test_sanitize_for_json(self):
        from tools.utils import sanitize_for_json

        data = {
            "username": "admin",
            "password": "secret123",
            "api_key": "key123",
            "settings": {"token": "tok123", "enabled": True},
        }

        result = sanitize_for_json(data)

        assert result["username"] == "admin"
        assert result["password"] == "***REDACTED***"
        assert result["api_key"] == "***REDACTED***"
        assert result["settings"]["token"] == "***REDACTED***"
        assert result["settings"]["enabled"] is True

    def test_sanitize_for_json_list(self):
        from tools.utils import sanitize_for_json

        items = [{"password": "x"}, {"name": "safe"}]
        result = sanitize_for_json(items)
        assert result[0]["password"] == "***REDACTED***"
        assert result[1]["name"] == "safe"

    def test_resolve_area_id_none_when_missing(self):
        from tools.utils import resolve_area_id

        entity = {"device_id": "dev_unknown"}
        assert resolve_area_id(entity, {}) is None

        entity_no_device = {}
        assert resolve_area_id(entity_no_device, {}) is None


class TestSanitizeLogLine:
    """Tests for sanitize_log_line security function."""

    def test_redacts_bearer_token(self):
        from tools.utils import sanitize_log_line

        line = "Authorization: Bearer eyABCDEFGHIJ.token.value"
        result = sanitize_log_line(line)
        assert "Bearer [REDACTED]" in result
        assert "eyABCDEFGHIJ" not in result

    def test_redacts_password(self):
        from tools.utils import sanitize_log_line

        assert "[REDACTED]" in sanitize_log_line("password=supersecret")
        assert "[REDACTED]" in sanitize_log_line("passwd: topsecret")

    def test_redacts_token(self):
        from tools.utils import sanitize_log_line

        assert "[REDACTED]" in sanitize_log_line("token=abc123xyz")
        assert "[REDACTED]" in sanitize_log_line("access_token=xyz")

    def test_redacts_api_key(self):
        from tools.utils import sanitize_log_line

        assert "[REDACTED]" in sanitize_log_line("api_key=mykey123")

    def test_redacts_ip_address(self):
        from tools.utils import sanitize_log_line

        result = sanitize_log_line("Connected from 192.168.1.100")
        assert "192.168.1.100" not in result
        assert "[IP_REDACTED]" in result

    def test_safe_line_unchanged(self):
        from tools.utils import sanitize_log_line

        line = "INFO Home Assistant started successfully"
        assert sanitize_log_line(line) == line


class TestGetRegistryCacheStats:
    """Tests for get_registry_cache_stats observability function."""

    def test_stats_structure(self):
        from tools.utils import get_registry_cache_stats, invalidate_registry_cache

        invalidate_registry_cache()
        stats = get_registry_cache_stats()
        for key in (
            "hits",
            "misses",
            "blocked",
            "total",
            "hit_rate_percent",
            "cached_keys",
        ):
            assert key in stats

    def test_hit_rate_zero_when_no_requests(self):
        from tools.utils import _REGISTRY_CACHE_STATS, get_registry_cache_stats

        _REGISTRY_CACHE_STATS["hits"] = 0
        _REGISTRY_CACHE_STATS["misses"] = 0
        stats = get_registry_cache_stats()
        assert stats["hit_rate_percent"] == 0.0


class TestRegistryPayloadStatus:
    """The read status travels with the same payload that carries the data."""

    @staticmethod
    def _write(tmp_path, name, content):
        storage = tmp_path / ".storage"
        storage.mkdir(exist_ok=True)
        path = storage / name
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path

    def test_absent_source_is_not_present_and_is_not_cached(self, tmp_path):
        from tools.utils import load_registry_with_status

        payload, readable = load_registry_with_status("core.entity_registry", str(tmp_path))

        assert readable is True
        assert payload == {}
        assert payload.present is False
        assert payload.readable is True

        self._write(tmp_path, "core.entity_registry", '{"data": {"entities": []}}')
        payload, readable = load_registry_with_status("core.entity_registry", str(tmp_path))

        assert readable is True
        assert payload.present is True
        assert payload.readable is True
        assert payload == {"data": {"entities": []}}

    def test_unreadable_source_is_not_cached(self, tmp_path):
        from tools.utils import load_registry_with_status

        path = self._write(tmp_path, "core.entity_registry", b'{"data": "\xff"}')
        payload, readable = load_registry_with_status("core.entity_registry", str(tmp_path))

        assert readable is False
        assert payload == {}
        assert payload.readable is False

        path.write_text('{"data": {"entities": []}}', encoding="utf-8")
        payload, readable = load_registry_with_status("core.entity_registry", str(tmp_path))

        assert readable is True
        assert payload == {"data": {"entities": []}}

    def test_unreadable_root_evicts_a_cached_valid_payload(self, tmp_path):
        from tools.utils import load_registry, load_registry_with_status

        path = self._write(tmp_path, "core.entity_registry", '{"data": {"entities": []}}')
        assert load_registry("core.entity_registry", str(tmp_path)) == {"data": {"entities": []}}

        path.write_text("null", encoding="utf-8")
        _payload, fresh_readable = load_registry_with_status(
            "core.entity_registry", str(tmp_path), use_cache=False
        )
        cached = load_registry("core.entity_registry", str(tmp_path))

        assert fresh_readable is False
        assert cached == {}
        assert cached.readable is False

    def test_unreadable_directory_is_not_mistaken_for_an_absent_registry(self, tmp_path):
        """Python 3.14 reports an unreadable path as non-existent; it is unreadable."""
        from tools.utils import load_registry_with_status

        self._write(tmp_path, "core.entity_registry", '{"data": {"entities": []}}')
        with (
            patch("tools.utils.Path.exists", return_value=False),
            patch("builtins.open", side_effect=PermissionError("permission denied")),
        ):
            payload, readable = load_registry_with_status(
                "core.entity_registry", str(tmp_path), use_cache=False
            )

        assert readable is False
        assert payload == {}
        assert payload.present is True
        assert payload.readable is False

    @pytest.mark.skipif(
        os.name != "posix" or _posix_root(),
        reason="directory permissions are only enforced on POSIX non-root",
    )
    def test_untraversable_storage_directory_is_unreadable(self, tmp_path):
        from tools.utils import load_registry_with_status

        self._write(tmp_path, "core.entity_registry", '{"data": {"entities": []}}')
        storage = tmp_path / ".storage"
        storage.chmod(0o000)
        try:
            payload, readable = load_registry_with_status(
                "core.entity_registry", str(tmp_path), use_cache=False
            )
        finally:
            storage.chmod(0o700)

        assert readable is False
        assert payload == {}
        assert payload.present is True

    @pytest.mark.parametrize(
        "document",
        ['["not", "an", "object"]', "null", '[["data", {"entities": []}]]'],
    )
    def test_non_object_document_is_unreadable(self, tmp_path, document):
        from tools.utils import load_registry_with_status

        self._write(tmp_path, "core.entity_registry", document)
        payload, readable = load_registry_with_status("core.entity_registry", str(tmp_path))

        assert readable is False
        assert payload == {}
        assert payload.readable is False

    def test_missing_config_path_has_no_source(self):
        from tools.utils import load_registry_with_status

        payload, readable = load_registry_with_status("core.entity_registry", None)

        assert readable is True
        assert payload == {}
        assert payload.present is False

    def test_cached_payload_keeps_its_read_status(self, tmp_path):
        from tools.utils import load_registry_with_status

        self._write(tmp_path, "core.entity_registry", '{"data": {"entities": []}}')
        first, first_readable = load_registry_with_status("core.entity_registry", str(tmp_path))
        second, second_readable = load_registry_with_status("core.entity_registry", str(tmp_path))

        assert first_readable is True
        assert second_readable is True
        assert first.present is True
        assert first.readable is True
        assert second is first


class TestLoadRegistryErrors:
    """Tests for error paths in load_registry."""

    def test_load_registry_json_decode_error(self):
        """JSONDecodeError should return {}."""
        from tools.utils import invalidate_registry_cache, load_registry

        invalidate_registry_cache()

        with patch("tools.utils.Path") as mock_path_class:
            mock_path = MagicMock()
            mock_path_class.return_value = mock_path
            mock_path.__truediv__ = MagicMock(return_value=mock_path)
            mock_path.exists.return_value = True

            with patch("builtins.open", create=True) as mock_open_fn:
                mock_file = MagicMock()
                mock_open_fn.return_value = mock_file
                mock_file.__enter__.return_value = mock_file
                mock_file.__exit__.return_value = False

                import json as json_module

                with patch("json.load") as mock_json_load:
                    mock_json_load.side_effect = json_module.JSONDecodeError("bad json", "{}", 0)
                    result = load_registry("core.entity_registry", "/config", use_cache=False)

        assert result == {}

    def test_load_registry_io_error(self):
        """IOError during file open should return {}."""
        from tools.utils import invalidate_registry_cache, load_registry

        invalidate_registry_cache()

        with patch("tools.utils.Path") as mock_path_class:
            mock_path = MagicMock()
            mock_path_class.return_value = mock_path
            mock_path.__truediv__ = MagicMock(return_value=mock_path)
            mock_path.exists.return_value = True
            with patch("builtins.open", side_effect=OSError("permission denied")):
                result = load_registry("core.entity_registry", "/config", use_cache=False)

        assert result == {}

    def test_invalidate_cache_by_config_path(self):
        """invalidate_registry_cache(config_path=...) removes matching keys."""
        from tools.utils import (
            _REGISTRY_CACHE,
            invalidate_registry_cache,
        )

        # Pre-populate cache
        _REGISTRY_CACHE["/config1/core.entity_registry"] = ({}, 0)
        _REGISTRY_CACHE["/config1/core.device_registry"] = ({}, 0)
        _REGISTRY_CACHE["/config2/core.entity_registry"] = ({}, 0)

        invalidate_registry_cache(config_path="/config1")
        remaining = list(_REGISTRY_CACHE.keys())
        assert "/config1/core.entity_registry" not in remaining
        assert "/config1/core.device_registry" not in remaining
        assert "/config2/core.entity_registry" in remaining

    def test_resolve_area_id_from_device_unknown(self):
        """resolve_area_id returns None when device not found in map."""
        from tools.utils import resolve_area_id

        entity = {"device_id": "nonexistent_dev"}
        device_map = {"other_dev": {"area_id": "kitchen"}}
        assert resolve_area_id(entity, device_map) is None


class TestTailLogFile:
    """Tests for tail_log_file utility."""

    def test_returns_lines(self, tmp_path):
        from tools.utils import tail_log_file

        log = tmp_path / "test.log"
        log.write_text("line1\nline2\nline3\n")
        mock_result = Mock(stdout="line2\nline3")
        with patch("tools.utils.subprocess.run", return_value=mock_result):
            lines = tail_log_file(str(log), lines=2)
        assert lines == ["line2", "line3"]

    def test_returns_empty_when_file_missing(self, tmp_path):
        from tools.utils import tail_log_file

        lines = tail_log_file(str(tmp_path / "nonexistent.log"), lines=10)
        assert lines == []

    def test_returns_empty_on_subprocess_error(self, tmp_path):
        import subprocess

        from tools.utils import tail_log_file

        log = tmp_path / "test.log"
        log.write_text("data")
        with patch("tools.utils.subprocess.run", side_effect=subprocess.SubprocessError("fail")):
            lines = tail_log_file(str(log), lines=5)
        assert lines == []


class TestErrorResponseExtended:
    """Tests for the extended (L2+) error contract helpers."""

    def test_error_dict_extended_minimal(self):
        from tools.utils import _error_dict_extended

        d = _error_dict_extended("TIMEOUT", "timed out", True)
        assert d["success"] is False
        assert d["error"]["code"] == "TIMEOUT"
        assert d["error"]["message"] == "timed out"
        assert d["error"]["retryable"] is True
        assert "suggestion" not in d["error"]
        assert "available_names" not in d["error"]

    def test_error_dict_extended_full(self):
        from tools.utils import _error_dict_extended

        d = _error_dict_extended(
            "INVALID_PARAM",
            "bad parameter",
            False,
            suggestion="fix it",
            available_names=["a", "b"],
        )
        assert d["error"]["suggestion"] == "fix it"
        assert d["error"]["available_names"] == ["a", "b"]

    def test_available_names_capped_at_50(self):
        from tools.utils import _error_dict_extended

        d = _error_dict_extended("X", "m", True, available_names=[str(i) for i in range(100)])
        assert len(d["error"]["available_names"]) == 50

    def test_error_response_extended_serializes(self):
        from tools.utils import _error_response_extended

        raw = _error_response_extended("HTTP_ERROR", "boom", True)
        parsed = json.loads(raw)
        assert parsed["success"] is False
        assert parsed["error"]["code"] == "HTTP_ERROR"
        assert parsed["error"]["retryable"] is True


class TestMakeHaRequestErrorCode:
    """Tests for the structured error siblings of make_ha_request."""

    @patch("tools.utils.requests")
    def test_connection_error_code(self, mock_requests, monkeypatch):
        import requests

        from tools.utils import make_ha_request

        monkeypatch.setattr(
            "tools.utils.socket.getaddrinfo",
            lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))],
        )
        mock_requests.exceptions = requests.exceptions
        mock_session = MagicMock()
        mock_requests.Session.return_value = mock_session
        mock_session.get.side_effect = requests.exceptions.ConnectionError("down")
        result = make_ha_request("http://h", "t", "/api/states", retries=1, backoff=0.01)
        assert result["success"] is False
        assert result["error_code"] == "HTTP_ERROR"
        assert result["retryable"] is True

    @patch("tools.utils.requests")
    def test_timeout_error_code(self, mock_requests, monkeypatch):
        import requests

        from tools.utils import make_ha_request

        monkeypatch.setattr(
            "tools.utils.socket.getaddrinfo",
            lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))],
        )
        mock_requests.exceptions = requests.exceptions
        mock_session = MagicMock()
        mock_requests.Session.return_value = mock_session
        mock_session.get.side_effect = requests.exceptions.Timeout("slow")
        result = make_ha_request("http://h", "t", "/api/states", retries=1, backoff=0.01)
        assert result["error_code"] == "TIMEOUT"
        assert result["retryable"] is True


class TestSanitizeResponseData:
    """Tests for the recursive response data sanitizer."""

    def test_sanitizes_jwt_in_string(self):
        from tools.utils import sanitize_response_data

        result = sanitize_response_data(
            "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dummy"
        )
        assert "eyJhbGciOi" not in str(result)
        assert "JWT_REDACTED" in str(result)

    def test_sanitizes_bearer_token_in_string(self):
        from tools.utils import sanitize_response_data

        result = sanitize_response_data("Authorization: Bearer abcdef123456")
        assert "abcdef123456" not in str(result)
        assert "[REDACTED]" in str(result)

    def test_sanitizes_token_value_in_string(self):
        from tools.utils import sanitize_response_data

        result = sanitize_response_data("token=my-secret-key")
        assert "my-secret-key" not in str(result)
        assert "REDACTED" in str(result)

    def test_sanitizes_nested_dict_values(self):
        from tools.utils import sanitize_response_data

        data = {"logs": ["token=abc123", {"msg": "Bearer xyz789"}]}
        result = sanitize_response_data(data)
        assert "abc123" not in str(result["logs"][0])
        assert "xyz789" not in str(result["logs"][1]["msg"])

    def test_sanitizes_ip_in_string(self):
        from tools.utils import sanitize_response_data

        result = sanitize_response_data("Host: 192.168.1.100 connected")
        assert "192.168.1.100" not in str(result)
        assert "IP_REDACTED" in str(result)

    def test_preserves_non_string_types(self):
        from tools.utils import sanitize_response_data

        assert sanitize_response_data(42) == 42
        assert sanitize_response_data(True) is True
        assert sanitize_response_data(None) is None
        assert sanitize_response_data(3.14) == 3.14

    def test_sanitizes_password_in_string(self):
        from tools.utils import sanitize_response_data

        result = sanitize_response_data("password=supersecret")
        assert "supersecret" not in str(result)
        assert "REDACTED" in str(result)


class TestBuildHistoryUrl:
    """Tests for _build_history_url helper."""

    def test_with_entity_id_and_minimal(self):
        from datetime import UTC, datetime

        from tools.utils import _build_history_url

        dt = datetime(2025, 6, 10, 12, 30, 0, tzinfo=UTC)
        url = _build_history_url(dt, entity_id=ENTITY_ID_LIGHT)
        assert url == (
            "/api/history/period/2025-06-10T12:30:00+00:00"
            f"?filter_entity_id={ENTITY_ID_LIGHT}"
            "&minimal_response=true"
        )
        # No URL-encoding artifacts from urllib.parse.quote
        assert "%3A" not in url
        assert "%2B" not in url
        assert "%2E" not in url

    def test_without_entity_id_not_minimal(self):
        from datetime import UTC, datetime

        from tools.utils import _build_history_url

        dt = datetime(2025, 6, 10, 12, 30, 0, tzinfo=UTC)
        url = _build_history_url(dt, minimal=False)
        assert url == ("/api/history/period/2025-06-10T12:30:00+00:00?minimal_response=false")
        assert "%3A" not in url

    def test_with_entity_id_not_minimal(self):
        from datetime import UTC, datetime

        from tools.utils import _build_history_url

        dt = datetime(2025, 6, 10, 12, 30, 0, tzinfo=UTC)
        url = _build_history_url(dt, entity_id="sensor.temp", minimal=False)
        assert url == (
            "/api/history/period/2025-06-10T12:30:00+00:00"
            "?filter_entity_id=sensor.temp"
            "&minimal_response=false"
        )

    def test_with_comma_separated_entity_ids(self):
        from datetime import UTC, datetime

        from tools.utils import _build_history_url

        dt = datetime(2025, 6, 10, 12, 30, 0, tzinfo=UTC)
        url = _build_history_url(dt, entity_id="light.a,light.b")
        assert "filter_entity_id=light.a,light.b" in url
        assert "%2C" not in url


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


class TestCleartextTransportGuard:
    """The bearer token is never sent over cleartext HTTP to non-local hosts."""

    def _allowed(self, url: str):
        with patch("tools.utils.requests") as mock_requests:
            mock_session = MagicMock()
            mock_requests.Session.return_value = mock_session
            mock_response = Mock()
            mock_response.json.return_value = {}
            mock_response.raise_for_status = Mock()
            mock_session.get.return_value = mock_response

            result = make_ha_request(url, "unit-test-token", "/api/states")

        assert mock_session.trust_env is False
        return result, mock_session

    def _refused(self, url: str):
        with patch("tools.utils.requests") as mock_requests:
            result = make_ha_request(url, "unit-test-token", "/api/states")
        mock_requests.Session.assert_not_called()
        return result

    def test_public_ip_literal_refused(self):
        result = self._refused("http://93.184.216.34:8123/api/states")

        assert result["success"] is False
        assert result["error_code"] == "INSECURE_TRANSPORT"

    def test_stalled_resolver_is_a_timeout_not_an_unsafe_destination(self, monkeypatch):
        import socket as socket_module
        import time as time_module

        def stalled(host, port, *args, **kwargs):
            time_module.sleep(1.0)
            return [
                (
                    socket_module.AF_INET,
                    socket_module.SOCK_STREAM,
                    6,
                    "",
                    ("10.0.0.5", 0),
                )
            ]

        monkeypatch.setattr("tools.utils.socket.getaddrinfo", stalled)
        monkeypatch.setattr("tools.utils._HOSTNAME_RESOLUTION_TIMEOUT_S", 0.15)
        started = time_module.monotonic()
        result = self._refused("http://slow.example.com:8123/api/states")

        assert result["success"] is False
        assert result["error_code"] == "TIMEOUT"
        assert result["retryable"] is True
        # The caller gets its deadline back long before the stalled lookup ends.
        assert time_module.monotonic() - started < 0.8

    def test_stalled_resolver_threads_are_bounded(self, monkeypatch):
        import threading
        import time as time_module

        import tools.utils as utils_module
        from tools.utils import HostnameResolutionTimeout, resolve_addresses

        monkeypatch.setattr(utils_module, "_HOSTNAME_RESOLUTION_TIMEOUT_S", 0.05)
        monkeypatch.setattr(utils_module, "_resolver_slots", threading.BoundedSemaphore(2))

        def stalled(host, port, *args, **kwargs):
            time_module.sleep(1.0)
            return []

        monkeypatch.setattr("tools.utils.socket.getaddrinfo", stalled)
        for _ in range(2):
            with pytest.raises(HostnameResolutionTimeout):
                resolve_addresses("slow.example.com", 8123, 0.05)

        # A stalled lookup cannot be cancelled and still holds its slot, so a third
        # caller must fail fast instead of adding another abandoned thread.
        started = time_module.monotonic()
        with pytest.raises(HostnameResolutionTimeout, match="too many"):
            resolve_addresses("slow.example.com", 8123, 5.0)
        assert time_module.monotonic() - started < 0.5

        # Once the stalled lookups end, their slots are free again.
        time_module.sleep(1.1)
        monkeypatch.setattr(
            "tools.utils.socket.getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("10.0.0.5", 8123))]
        )
        assert resolve_addresses("ready.example.com", 8123, 1.0)

    def test_resolver_lookup_releases_the_semaphore_it_acquired(self, monkeypatch):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        import tools.utils as utils_module

        acquired_slots = threading.BoundedSemaphore(1)
        replacement_slots = threading.BoundedSemaphore(0)
        lookup_started = threading.Event()
        finish_lookup = threading.Event()

        def gated_lookup(host, port, *args, **kwargs):
            lookup_started.set()
            finish_lookup.wait(timeout=2)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 8123))]

        monkeypatch.setattr(utils_module, "_resolver_slots", acquired_slots)
        monkeypatch.setattr("tools.utils.socket.getaddrinfo", gated_lookup)

        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(utils_module.resolve_addresses, "slow.example.com", 8123, 2)
            try:
                assert lookup_started.wait(timeout=1)
                monkeypatch.setattr(utils_module, "_resolver_slots", replacement_slots)
            finally:
                finish_lookup.set()

            assert pending.result(timeout=2) == [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 8123))
            ]

        assert acquired_slots.acquire(blocking=False)
        acquired_slots.release()
        assert not replacement_slots.acquire(blocking=False)

    def test_private_ip_literal_allowed(self):
        result, _ = self._allowed("http://192.168.1.50:8123/api/states")

        assert result["success"] is True

    def test_loopback_literal_allowed(self):
        result, _ = self._allowed("http://127.0.0.1:8123/api/states")

        assert result["success"] is True

    def test_single_label_hostname_resolving_private_is_pinned(self, monkeypatch):
        import socket as socket_module

        private = [(socket_module.AF_INET, socket_module.SOCK_STREAM, 6, "", ("172.20.0.5", 0))]
        monkeypatch.setattr("tools.utils.socket.getaddrinfo", lambda *a, **k: private)
        result, session = self._allowed("http://homeassistant:8123/api/states")

        assert result["success"] is True
        assert session.get.call_args[0][0].startswith("http://172.20.0.5:8123")

    def test_single_label_hostname_resolving_public_refused(self, monkeypatch):
        import socket as socket_module

        public = [
            (
                socket_module.AF_INET,
                socket_module.SOCK_STREAM,
                6,
                "",
                ("93.184.216.34", 0),
            )
        ]
        monkeypatch.setattr("tools.utils.socket.getaddrinfo", lambda *a, **k: public)
        result = self._refused("http://homeassistant:8123/api/states")

        assert result["success"] is False
        assert result["error_code"] == "INSECURE_TRANSPORT"

    def test_mdns_style_hostname_validated_and_pinned(self, monkeypatch):
        import socket as socket_module

        private = [(socket_module.AF_INET, socket_module.SOCK_STREAM, 6, "", ("192.168.1.8", 0))]
        monkeypatch.setattr("tools.utils.socket.getaddrinfo", lambda *a, **k: private)
        result, session = self._allowed("http://homeassistant.local:8123/api/states")

        assert result["success"] is True
        assert session.get.call_args[0][0].startswith("http://192.168.1.8:8123")

    def test_mdns_style_hostname_resolving_public_refused(self, monkeypatch):
        import socket as socket_module

        public = [
            (
                socket_module.AF_INET,
                socket_module.SOCK_STREAM,
                6,
                "",
                ("93.184.216.34", 0),
            )
        ]
        monkeypatch.setattr("tools.utils.socket.getaddrinfo", lambda *a, **k: public)
        result = self._refused("http://homeassistant.local:8123/api/states")

        assert result["success"] is False
        assert result["error_code"] == "INSECURE_TRANSPORT"

    def test_hostname_resolving_to_public_address_refused(self, monkeypatch):
        import socket as socket_module

        def fake_getaddrinfo(host, port, *args, **kwargs):
            return [
                (
                    socket_module.AF_INET,
                    socket_module.SOCK_STREAM,
                    6,
                    "",
                    ("93.184.216.34", 0),
                )
            ]

        monkeypatch.setattr("tools.utils.socket.getaddrinfo", fake_getaddrinfo)
        result = self._refused("http://ha.example.com:8123/api/states")

        assert result["success"] is False
        assert result["error_code"] == "INSECURE_TRANSPORT"

    def test_hostname_resolving_to_private_address_allowed(self, monkeypatch):
        import socket as socket_module

        def fake_getaddrinfo(host, port, *args, **kwargs):
            return [
                (
                    socket_module.AF_INET,
                    socket_module.SOCK_STREAM,
                    6,
                    "",
                    ("10.0.0.8", 0),
                )
            ]

        monkeypatch.setattr("tools.utils.socket.getaddrinfo", fake_getaddrinfo)
        result, session = self._allowed("http://ha.example.com:8123/api/states")

        assert result["success"] is True
        assert session.get.call_args[0][0].startswith("http://10.0.0.8:8123")

    def test_unresolvable_dotted_hostname_refused(self, monkeypatch):
        def raising_getaddrinfo(host, port, *args, **kwargs):
            raise socket_module.gaierror(8, "nodename nor servname provided")

        import socket as socket_module

        monkeypatch.setattr("tools.utils.socket.getaddrinfo", raising_getaddrinfo)
        result = self._refused("http://unreachable.example.com:8123/api/states")

        assert result["success"] is False
        assert result["error_code"] == "INSECURE_TRANSPORT"

    def test_https_always_allowed(self):
        with patch("tools.utils.requests") as mock_requests:
            mock_session = MagicMock()
            mock_requests.Session.return_value = mock_session
            mock_response = Mock()
            mock_response.json.return_value = {}
            mock_response.raise_for_status = Mock()
            mock_session.get.return_value = mock_response

            result = make_ha_request("https://ha.example.com:8123", "tok", "/api/states")

        assert result["success"] is True

    def test_environment_proxies_are_ignored_for_cleartext(self, monkeypatch):
        monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.com:3128")
        monkeypatch.setenv("ALL_PROXY", "http://proxy.example.com:3128")
        result, session = self._allowed("http://192.168.1.50:8123/api/states")

        assert result["success"] is True
        assert session.trust_env is False

    def test_dns_rebinding_is_reevaluated_per_request(self, monkeypatch):
        """A hostname approval is never cached: DNS answers are honored fresh."""
        import socket as socket_module

        public = [
            (
                socket_module.AF_INET,
                socket_module.SOCK_STREAM,
                6,
                "",
                ("93.184.216.34", 0),
            )
        ]
        private = [(socket_module.AF_INET, socket_module.SOCK_STREAM, 6, "", ("10.0.0.8", 0))]

        monkeypatch.setattr("tools.utils.socket.getaddrinfo", lambda *a, **k: public)
        refused = self._refused("http://ha.example.com:8123/api/states")
        assert refused["success"] is False

        monkeypatch.setattr("tools.utils.socket.getaddrinfo", lambda *a, **k: private)
        result, session = self._allowed("http://ha.example.com:8123/api/states")
        assert result["success"] is True
        assert session.get.call_args[0][0].startswith("http://10.0.0.8:8123")


class TestValidateEntityId:
    """Entity id grammar gate: validate, never coerce."""

    def test_accepts_valid_and_returns_input_unchanged(self):
        from tools.utils import validate_entity_id

        assert validate_entity_id("light.living_room") == "light.living_room"
        assert validate_entity_id("sensor.temperature_2") == "sensor.temperature_2"

    def test_rejects_non_string(self):
        from tools.utils import validate_entity_id

        for bad in (123, None, ["light.a"], ("light.a",)):
            with pytest.raises(ValueError):
                validate_entity_id(bad)

    def test_rejects_over_255_characters(self):
        from tools.utils import validate_entity_id

        with pytest.raises(ValueError, match="255"):
            validate_entity_id("light." + "a" * 300)

    def test_rejects_bad_grammar(self):
        from tools.utils import validate_entity_id

        for bad in (
            "Light.LivingRoom",
            "light.a__b",
            "light._a",
            "light_a",
            "light.",
            ".light.a",
            "light.a b",
            "light.a/b",
            "",
        ):
            with pytest.raises(ValueError):
                validate_entity_id(bad)


class TestHaApiUrlBuilders:
    """Validated HA REST API URL builders; raw path segments, no quoting."""

    def test_state_url(self):
        from tools.utils import ha_state_url

        assert ha_state_url(ENTITY_ID_LIGHT) == f"/api/states/{ENTITY_ID_LIGHT}"

    def test_state_url_rejects_bad_entity(self):
        from tools.utils import ha_state_url

        with pytest.raises(ValueError):
            ha_state_url("light/../admin")

    def test_logbook_url_raw_path_and_query_window(self):
        from tools.utils import ha_logbook_url

        url = ha_logbook_url(
            "2026-12-27T10:00:00+00:00",
            ENTITY_ID_LIGHT,
            "2026-12-28T10:00:00+00:00",
        )
        assert url.startswith("/api/logbook/2026-12-27T10:00:00+00:00?")
        # Raw path segment: no encoding artifacts in the path itself.
        assert "%3A" not in url.split("?", 1)[0]
        assert f"entity={ENTITY_ID_LIGHT}" in url
        assert "end_time=2026-12-28T10%3A00%3A00%2B00%3A00" in url

    def test_logbook_url_rejects_bad_entity(self):
        from tools.utils import ha_logbook_url

        with pytest.raises(ValueError):
            ha_logbook_url("2026-12-27T10:00:00", "bad id", "2026-12-28T10:00:00")

    def test_logbook_url_rejects_bad_timestamp(self):
        from tools.utils import ha_logbook_url

        for ts in ("not-a-time", "", "../../etc", "2026-12-27"):
            with pytest.raises(ValueError):
                ha_logbook_url(ts, ENTITY_ID_LIGHT, "2026-12-28T10:00:00")

    def test_history_url_joined_ids_and_minimal_flag(self):
        from tools.utils import ha_history_url

        url = ha_history_url("2026-12-27T10:00:00Z", ["light.a", "sensor.b"], True)
        assert url.startswith("/api/history/period/2026-12-27T10:00:00Z?")
        assert "%3A" not in url.split("?", 1)[0]
        assert "filter_entity_id=light.a%2Csensor.b" in url
        assert "minimal_response=true" in url

    def test_history_url_minimal_false(self):
        from tools.utils import ha_history_url

        url = ha_history_url("2026-12-27T10:00:00", [ENTITY_ID_LIGHT], False)
        assert "minimal_response=false" in url

    def test_history_url_rejects_bad_entity_in_list(self):
        from tools.utils import ha_history_url

        with pytest.raises(ValueError):
            ha_history_url("2026-12-27T10:00:00", [ENTITY_ID_LIGHT, "no dot"], False)

    def test_history_url_rejects_bad_timestamp(self):
        from tools.utils import ha_history_url

        with pytest.raises(ValueError):
            ha_history_url("yesterday", [ENTITY_ID_LIGHT], False)


class TestPathTimestampGate:
    """ISO-8601 path-segment gate used by the URL builders."""

    def test_accepts_iso_variants(self):
        from tools.utils import _validated_path_timestamp

        accepted = (
            "2026-12-27T10:00:00",
            "2026-12-27 10:00:00",
            "2026-12-27T10:00:00.123456",
            "2026-12-27T10:00:00.123456+02:00",
            "2026-12-27T10:00:00Z",
            "2026-12-27T10:00:00z",
        )
        for ts in accepted:
            assert _validated_path_timestamp(ts) == ts

    def test_rejects_non_string(self):
        from tools.utils import _validated_path_timestamp

        with pytest.raises(ValueError, match="string"):
            _validated_path_timestamp(1735284000)

    def test_rejects_non_iso_shapes(self):
        from tools.utils import _validated_path_timestamp

        for bad in ("", "2026-12-27", "10:00:00", "?x=1", "2026-12-27#frag"):
            with pytest.raises(ValueError):
                _validated_path_timestamp(bad)


class TestFinalSanitizerProvenanceParity:
    """Final-response boundary must preserve fixed provenance labels and
    coerce non-string keys through the same credential classification
    (final product reconciliation #106)."""

    def test_fixed_provenance_labels_survive_sensitive_keys(self):
        from tools.utils import sanitize_response_data

        data = {
            "inputs_source": {"password": "blueprint_default", "token": "explicit_user"},
            "inputs": {"password": "hunter2", "token": "SYNTHMARK-TOKEN-VALUE"},
        }
        # Producer-gated call (explicit trusted_provenance opt-in): labels
        # survive ONLY inside the depth-0 trusted container; credential
        # values stay masked regardless.
        out = sanitize_response_data(data, trusted_provenance=True)
        src = out["inputs_source"]
        assert src["password"] == "blueprint_default"
        assert src["token"] == "explicit_user"
        # Real credential values under sensitive keys stay masked.
        assert out["inputs"]["password"] == "***REDACTED***"
        assert out["inputs"]["token"] == "***REDACTED***"
        # A credential-shaped value under a sensitive key is still masked.
        leaked = sanitize_response_data({"password": "blueprint_default_extra"})
        assert leaked["password"] == "***REDACTED***"
        # Generic (non-producer) call: policy unavailable — the identical
        # payload gets ordinary credential protection everywhere.
        generic = sanitize_response_data(json.loads(json.dumps(data)))
        assert generic["inputs_source"]["password"] == "***REDACTED***"
        assert generic["inputs_source"]["token"] == "***REDACTED***"
        assert generic["inputs"]["password"] == "***REDACTED***"

    def test_nonstring_keys_cross_same_classification(self):
        from tools.utils import is_sensitive_key, sanitize_response_data

        # Parity: non-string keys are classified through str() coercion.
        assert is_sensitive_key(12345) is False
        assert is_sensitive_key("password") is True
        data = {12345: "value", True: "flag", "password": "hunter2"}
        out = sanitize_response_data(data)
        assert out[12345] == "value"
        assert out[True] == "flag"
        assert out["password"] == "***REDACTED***"

    def test_redaction_collision_charges_only_final_key(self):
        """G14-F03: discarded suffix candidates are not billed.

        Keys 'password=aaa' and 'password=bbb' sanitize to the SAME
        'password=[REDACTED]' — a real collision. With a budget sized to
        the exact final projection, the fixed final-only charging admits;
        the previous discarded-candidate over-charging would refuse.
        """
        from tools.utils import redact_public_tree

        out = redact_public_tree(
            {"password=aaa": 1, "password=bbb": 2},
            max_bytes=10**9,
        )
        keys = sorted(str(k) for k in out)
        assert keys[0] == "password=[REDACTED]"
        assert keys[1] == "password=[REDACTED]#2"
        assert len(set(keys)) == 2
        out_tight = redact_public_tree(
            {"password=aaa": 1, "password=bbb": 2},
            max_bytes=80,
        )
        assert len(out_tight) == 2
