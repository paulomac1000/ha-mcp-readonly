"""Retry contract of make_ha_request: non-retryable 4xx stops the loop."""

from unittest.mock import MagicMock, patch

import requests

from tools.utils import make_ha_request


def test_4xx_is_not_retried_even_with_retries_enabled():
    """A classified non-retryable HTTP error must not consume backoff retries."""
    rejected = MagicMock()
    rejected.raise_for_status.side_effect = requests.exceptions.HTTPError(
        "401 Client Error", response=type("R", (), {"status_code": 401})()
    )
    with patch("tools.utils.requests") as mock_requests:
        mock_requests.exceptions = requests.exceptions
        session = MagicMock()
        session.get.return_value = rejected
        mock_requests.Session.return_value = session

        result = make_ha_request(
            "https://ha.example.com:8123",
            "token",
            "/api/states",
            retries=5,
            backoff=0.01,
        )

    assert session.get.call_count == 1, "4xx must not be retried"
    assert result["success"] is False
    assert result["retryable"] is False


def test_5xx_is_retried_then_succeeds():
    """Server-side errors keep the retry contract."""
    server_error = MagicMock()
    server_error.raise_for_status.side_effect = requests.exceptions.HTTPError(
        "503 Service Unavailable", response=type("R", (), {"status_code": 503})()
    )
    ok = MagicMock()
    ok.json.return_value = {"state": "on"}
    ok.raise_for_status = MagicMock()
    with patch("tools.utils.requests") as mock_requests:
        mock_requests.exceptions = requests.exceptions
        session = MagicMock()
        session.get.side_effect = [server_error, ok]
        mock_requests.Session.return_value = session

        result = make_ha_request(
            "https://ha.example.com:8123",
            "token",
            "/api/states",
            retries=2,
            backoff=0.01,
        )

    assert session.get.call_count == 2
    assert result["success"] is True
