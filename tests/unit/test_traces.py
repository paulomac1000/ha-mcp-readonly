"""Tests for the authorized execution-evidence trace reader (tools/traces.py)."""

import asyncio
import inspect
import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest

from tools import traces as traces_module
from tools.traces import (
    MAX_ACTIONS,
    MAX_CHANGED_VARIABLE_ENTRIES,
    MAX_ERRORS,
    MAX_TRIGGER_CHARS,
    MAX_VARIABLE_NAME_CHARS,
    register_traces_tools,
)
from tools.ws_transport import (
    HaWebSocketSession,
    TransportLimits,
    WebSocketAuthError,
    WebSocketDeadlineError,
    WebSocketOversizedError,
    WebSocketProtocolError,
    WebSocketRemoteError,
)

NOW = datetime(2026, 11, 27, 12, 0, 0, tzinfo=UTC)
HA_VERSION = "2026.9.1"
ITEM_ID = "evening_lights"
CANARY = "CANARY-7f3a9c-never-return-me"


def _ts(*, day: int = 27, hour: int = 10, minute: int = 0) -> dict[str, str]:
    """Official timestamp object: HA's JSON encoder renders datetimes with isoformat()."""
    start = datetime(2026, 11, day, hour, minute, 0, 123456, tzinfo=UTC)
    return {"start": start.isoformat(), "finish": (start + timedelta(seconds=1)).isoformat()}


def _summary(run_id: str, timestamp: Any, state: str = "stopped", **extra: Any) -> dict[str, Any]:
    """Official ``trace/list`` summary shape from Home Assistant 2026.9.1."""
    return {
        "last_step": "action/0",
        "run_id": run_id,
        "state": state,
        "script_execution": None,
        "timestamp": timestamp,
        "domain": "automation",
        "item_id": ITEM_ID,
        "trigger": "time pattern",
        **extra,
    }


def _detail(
    run_id: str,
    variables: int = 2,
    *,
    domain: str = "automation",
    item_id: str = ITEM_ID,
    **extra: Any,
) -> dict[str, Any]:
    """Official ``trace/get`` shape from Home Assistant 2026.9.1."""
    trace_nodes: dict[str, Any] = {
        "trigger/0": [
            {"changed_variables": {"trigger": "time"}, "error": None},
        ],
        "action/0": [
            {"changed_variables": {}, "error": None},
        ],
        "action/1": [
            {
                "changed_variables": {
                    f"var_{index}": f"value-{index}" for index in range(variables)
                },
                "error": "service call failed",
            },
        ],
    }
    return {
        "last_step": "action/1",
        "run_id": run_id,
        "state": "stopped",
        "script_execution": "finished",
        "timestamp": _ts(),
        "domain": domain,
        "item_id": item_id,
        "trigger": "time pattern",
        "trace": trace_nodes,
        "config": {"alias": "Evening lights", "trigger": []},
        "blueprint_inputs": {"secret_field": "should-not-leak"},
        "context": {"id": f"ctx-{run_id}", "parent_id": None, "user_id": None},
        **extra,
    }


def _list_payload() -> list[dict[str, Any]]:
    return [
        _summary("run1", _ts(hour=8)),
        _summary("run2", _ts()),
        _summary("run3", _ts(hour=11)),
    ]


class FakeSession:
    """Deterministic WebSocket session fake with the real transport's lifecycle rule."""

    def __init__(self, outcomes: dict[str, Any]):
        self._outcomes = dict(outcomes)
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.closed = False
        self.calls_at_close: int | None = None

    def request(self, command: str, payload: dict[str, Any] | None = None) -> Any:
        if self.closed:
            raise WebSocketProtocolError("session is closed")
        self.calls.append((command, payload))
        outcome = self._outcomes.get(command)
        if isinstance(outcome, Exception):
            raise outcome
        if callable(outcome):
            return outcome(payload)
        return outcome

    def close(self) -> None:
        if not self.closed:
            self.calls_at_close = len(self.calls)
        self.closed = True


class SlowFakeSession(FakeSession):
    """A backend whose every command blocks, like a real WebSocket round trip."""

    def request(self, command: str, payload: dict[str, Any] | None = None) -> Any:
        time.sleep(0.3)
        return super().request(command, payload)


class FrameConnection:
    """Scripted connection exposing the ``websockets.sync.client`` surface."""

    def __init__(self, frames: list[dict[str, Any]]):
        self._frames = [json.dumps(frame) for frame in frames]
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    def recv(self, timeout: float | None = None) -> str:
        if self._frames:
            return self._frames.pop(0)
        raise TimeoutError("no scripted frame left")

    def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _fixed_now():
    with patch("tools.traces._now_utc", return_value=NOW):
        yield


def _register(mock_mcp, ha_url="http://localhost:8123", ha_token="token"):
    register_traces_tools(mock_mcp, ha_url, ha_token)
    return mock_mcp._tools["get_automation_execution_evidence"]


async def _call(tool, **kwargs):
    result = tool(**kwargs)
    if inspect.isawaitable(result):
        result = await result
    return json.loads(result)


def _ok_session(trace_get=lambda payload: _detail(str(payload["run_id"])), **overrides):
    outcomes: dict[str, Any] = {
        "get_config": {"version": HA_VERSION},
        "trace/list": _list_payload(),
        "trace/get": trace_get,
    }
    outcomes.update(overrides)
    return FakeSession(outcomes)


class TestValidation:
    @pytest.mark.parametrize("domain", ["scene", [], {}, None, 7])
    @pytest.mark.asyncio
    async def test_invalid_domain_is_rejected(self, mock_mcp, domain):
        tool = _register(mock_mcp)
        data = await _call(tool, domain=domain, item_id=ITEM_ID)
        assert data["success"] is False
        assert data["error"]["code"] == "INVALID_ARGUMENTS"

    @pytest.mark.asyncio
    async def test_empty_item_id_is_rejected(self, mock_mcp):
        tool = _register(mock_mcp)
        data = await _call(tool, domain="automation", item_id="  ")
        assert data["success"] is False
        assert data["error"]["code"] == "INVALID_ARGUMENTS"

    @pytest.mark.asyncio
    async def test_non_string_item_id_is_rejected(self, mock_mcp):
        tool = _register(mock_mcp)
        data = await _call(tool, domain="automation", item_id=123)
        assert data["success"] is False
        assert data["error"]["code"] == "INVALID_ARGUMENTS"

    @pytest.mark.parametrize("hours", [0, -1, 169, "24", True, 1.5])
    @pytest.mark.asyncio
    async def test_hours_bounds_are_enforced(self, mock_mcp, hours):
        tool = _register(mock_mcp)
        data = await _call(tool, domain="automation", item_id=ITEM_ID, hours=hours)
        assert data["success"] is False
        assert data["error"]["code"] == "INVALID_ARGUMENTS"

    @pytest.mark.parametrize("limit", [0, 21, "5", True])
    @pytest.mark.asyncio
    async def test_limit_bounds_are_enforced(self, mock_mcp, limit):
        tool = _register(mock_mcp)
        data = await _call(tool, domain="automation", item_id=ITEM_ID, limit=limit)
        assert data["success"] is False
        assert data["error"]["code"] == "INVALID_ARGUMENTS"

    @pytest.mark.asyncio
    async def test_missing_token_fails_closed(self, mock_mcp):
        register_traces_tools(mock_mcp, "http://localhost:8123", "")
        tool = mock_mcp._tools["get_automation_execution_evidence"]
        data = await _call(tool, domain="automation", item_id=ITEM_ID)
        assert data["success"] is False
        assert data["error"]["code"] == "CONFIG_ERROR"

    @pytest.mark.asyncio
    async def test_empty_run_id_is_rejected(self, mock_mcp):
        tool = _register(mock_mcp)
        data = await _call(tool, domain="automation", item_id=ITEM_ID, run_id="   ")
        assert data["success"] is False
        assert data["error"]["code"] == "INVALID_ARGUMENTS"


class TestSessionLifecycle:
    @pytest.mark.asyncio
    async def test_session_stays_open_until_every_selected_trace_is_read(self, mock_mcp):
        session = _ok_session()
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID, limit=2)

        assert data["success"] is True
        assert [command for command, _payload in session.calls] == [
            "get_config",
            "trace/list",
            "trace/get",
            "trace/get",
        ]
        assert session.calls_at_close == 4
        assert session.closed is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("failure", "code"),
        [
            (WebSocketDeadlineError("slow"), "DEADLINE_EXCEEDED"),
            (WebSocketAuthError("rejected"), "TRACE_UNAUTHORIZED"),
            (WebSocketOversizedError("huge"), "TRACE_OVERSIZED"),
        ],
    )
    async def test_list_failure_closes_the_session(self, mock_mcp, failure, code):
        session = _ok_session(**{"trace/list": failure})
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID)
        assert data["error"]["code"] == code
        assert session.closed is True

    @pytest.mark.asyncio
    async def test_failed_explicit_detail_closes_the_session(self, mock_mcp):
        session = _ok_session(trace_get=["not", "a", "dict"])
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID, run_id="run2")
        assert data["error"]["code"] == "TRACE_MALFORMED"
        assert session.closed is True

    def test_fake_session_refuses_requests_after_close_like_the_real_transport(self):
        session = FakeSession({"get_config": {}})
        session.close()
        with pytest.raises(WebSocketProtocolError, match="closed"):
            session.request("trace/get")

    @pytest.mark.asyncio
    async def test_open_session_preserves_original_invocation_deadline(self, mock_mcp):
        from tools import traces as traces_module

        with (
            patch("tools.traces.current_deadline_monotonic", return_value=105.0),
            patch("tools.traces.time.monotonic", return_value=103.0),
            patch("tools.traces.HaWebSocketSession.connect") as connect,
        ):
            traces_module._open_session("http://127.0.0.1:8123", "token")

        assert connect.call_args.kwargs["deadline_monotonic"] == 105.0
        assert connect.call_args.kwargs["limits"].session_deadline_s == pytest.approx(2.0)

    @pytest.mark.asyncio
    async def test_real_transport_reads_list_then_detail_then_closes(self, mock_mcp):
        frames = [
            {"type": "auth_required", "ha_version": HA_VERSION},
            {"type": "auth_ok", "ha_version": HA_VERSION},
            {"id": 1, "type": "result", "success": True, "result": {"version": HA_VERSION}},
            {
                "id": 2,
                "type": "result",
                "success": True,
                "result": [_summary("run1", _ts(hour=11))],
            },
            {"id": 3, "type": "result", "success": True, "result": _detail("run1")},
        ]
        connection = FrameConnection(frames)
        real = HaWebSocketSession(
            connection,
            access_token="token",
            limits=TransportLimits(command_timeout_s=1.0, session_deadline_s=5.0),
        )
        with patch("tools.traces.HaWebSocketSession.connect", return_value=real):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID)

        assert data["success"] is True
        assert data["selected_run_ids"] == ["run1"]
        assert connection.closed is True
        assert [frame["type"] for frame in connection.sent[1:]] == [
            "get_config",
            "trace/list",
            "trace/get",
        ]
        assert connection.sent[2] == {
            "id": 2,
            "type": "trace/list",
            "domain": "automation",
            "item_id": ITEM_ID,
        }


class TestSelectionAndProjection:
    @pytest.mark.asyncio
    async def test_happy_path_projects_bounded_evidence(self, mock_mcp):
        def detail_for(payload):
            run_id = str(payload["run_id"])
            return _detail(run_id, timestamp=_ts(hour=11 if run_id == "a-new" else 10))

        session = _ok_session(
            trace_get=detail_for,
            **{
                "trace/list": [
                    _summary("z-old", _ts(hour=10)),
                    _summary("a-new", _ts(hour=11)),
                ]
            },
        )
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID, limit=2)

        assert data["success"] is True
        assert data["domain"] == "automation"
        assert data["item_id"] == ITEM_ID
        assert data["ha_version"] == HA_VERSION
        assert data["source"]["kind"] == "HA_WEBSOCKET_TRACE_API"
        assert data["authority"]["required_scope"] == "administrator"
        assert data["authority"]["credential_authenticated"] is True
        assert "llat_authenticated" not in data["authority"]
        assert data["requested_utc_window"]["end_utc"] == NOW.isoformat()
        assert data["requested_utc_window"]["hours"] == 24

        # The newer run sorts first by timestamp even though its ID sorts last.
        assert len(data["evidence"]) == 2
        assert data["selected_run_ids"] == ["a-new", "z-old"]
        assert data["retention"]["completeness"] == "RETAINED_TRACES_ONLY"
        assert data["covered_utc_window"]["observed_runs"] == 2

        newest = data["evidence"][0]
        assert newest["run_id"] == "a-new"
        assert newest["state"] == "stopped"
        assert newest["script_execution"] == "finished"
        assert newest["last_step"] == "action/1"
        assert newest["timestamp"]["start"] == "2026-11-27T11:00:00.123456+00:00"
        assert newest["timestamp"]["finish"] == "2026-11-27T11:00:01.123456+00:00"
        assert newest["context"]["id"] == "ctx-a-new"
        assert newest["trigger"] == "time pattern"
        assert newest["not_triggered"] is False
        assert newest["run_error"] is False
        assert session.calls_at_close == 4
        assert session.closed is True

    @pytest.mark.asyncio
    async def test_window_filters_out_older_runs(self, mock_mcp):
        session = _ok_session(
            trace_get=_detail("new"),
            **{
                "trace/list": [
                    _summary("old", _ts(day=1, hour=8)),
                    _summary("new", _ts(hour=11)),
                ]
            },
        )
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID)

        assert data["success"] is True
        assert data["selected_run_ids"] == ["new"]

    @pytest.mark.asyncio
    async def test_explicit_run_id_returns_single_evidence(self, mock_mcp):
        session = _ok_session(trace_get=_detail("run2"))
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID, run_id="run2")

        assert data["success"] is True
        assert data["evidence"] and data["evidence"][0]["run_id"] == "run2"
        assert data["run_id"] == "run2"
        trace_call = [call for call in session.calls if call[0] == "trace/get"]
        assert trace_call[0][1] == {
            "domain": "automation",
            "item_id": ITEM_ID,
            "run_id": "run2",
        }

    @pytest.mark.asyncio
    async def test_unknown_explicit_run_id_is_not_retained(self, mock_mcp):
        session = _ok_session(trace_get=_detail("run3"))
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID, run_id="missing")

        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_NOT_RETAINED"

    @pytest.mark.asyncio
    async def test_no_matching_runs_is_not_retained(self, mock_mcp):
        session = _ok_session(trace_get=_detail("run3"), **{"trace/list": []})
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID)

        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_NOT_RETAINED"

    @pytest.mark.asyncio
    async def test_other_item_ids_are_filtered_out(self, mock_mcp):
        summary = _summary("run9", _ts(hour=11))
        summary["item_id"] = "other_automation"
        session = _ok_session(trace_get=_detail("run9"), **{"trace/list": [summary]})
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID)

        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_NOT_RETAINED"

    @pytest.mark.asyncio
    async def test_non_matching_domain_entries_are_filtered_out(self, mock_mcp):
        summary = _summary("run9", _ts(hour=11))
        summary["domain"] = "script"
        session = _ok_session(trace_get=_detail("run9"), **{"trace/list": [summary]})
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID)

        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_NOT_RETAINED"

    @pytest.mark.asyncio
    async def test_not_triggered_run_is_labeled(self, mock_mcp):
        session = _ok_session(
            trace_get=_detail("run3", not_triggered=True),
            **{"trace/list": [_summary("run3", _ts(hour=11), not_triggered=True)]},
        )
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID)

        assert data["success"] is True
        assert data["evidence"][0]["not_triggered"] is True

    @pytest.mark.asyncio
    async def test_detail_for_another_item_is_malformed_for_an_explicit_run(self, mock_mcp):
        session = _ok_session(trace_get=_detail("run2", item_id="other_automation"))
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID, run_id="run2")

        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_MALFORMED"

    @pytest.mark.asyncio
    async def test_recent_detail_identity_conflict_is_malformed(self, mock_mcp):
        def detail_for(payload):
            run_id = str(payload["run_id"])
            if run_id == "run3":
                return _detail(run_id, item_id="other_automation")
            return _detail(run_id)

        session = _ok_session(trace_get=detail_for)
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID, limit=2)

        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_MALFORMED"

    @pytest.mark.asyncio
    async def test_explicit_lookup_reports_retention_inside_the_window_only(self, mock_mcp):
        session = _ok_session(
            trace_get=_detail("old"),
            **{"trace/list": [_summary("old", _ts(day=1, hour=8)), _summary("run2", _ts())]},
        )
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID, run_id="old")
        assert data["success"] is True
        assert data["selected_run_ids"] == ["old"]
        # Only run2 lies inside the requested window. The explicit run is older than the
        # window, so it is neither counted as retained in the window nor subtracted from it.
        assert data["retention"]["matching_runs_in_window"] == 1
        assert data["retention"]["omitted_runs"] == 1

    @pytest.mark.asyncio
    async def test_recent_runs_newer_than_the_reported_window_end_are_not_selected(self, mock_mcp):
        session = _ok_session(
            trace_get=_detail("future"),
            **{"trace/list": [_summary("future", _ts(hour=12, minute=30))]},
        )
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID)
        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_NOT_RETAINED"


class TestItemScoping:
    @pytest.mark.asyncio
    async def test_trace_list_is_scoped_to_the_requested_item(self, mock_mcp):
        session = _ok_session()
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            await _call(tool, domain="automation", item_id=ITEM_ID)
        list_call = [call for call in session.calls if call[0] == "trace/list"]
        assert list_call[0][1] == {"domain": "automation", "item_id": ITEM_ID}


class TestScriptDomain:
    @pytest.mark.asyncio
    async def test_script_domain_lists_script_traces(self, mock_mcp):
        script_summary = _summary("srun1", _ts(hour=11), domain="script", item_id="cleanup_job")
        session = _ok_session(
            trace_get=_detail("srun1", domain="script", item_id="cleanup_job"),
            **{"trace/list": [script_summary]},
        )
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="script", item_id="cleanup_job")

        assert data["success"] is True
        list_call = [call for call in session.calls if call[0] == "trace/list"]
        assert list_call[0][1] == {"domain": "script", "item_id": "cleanup_job"}


class TestOfficialTimestampShape:
    async def _response(self, mock_mcp, summaries, run_id=None):
        session = _ok_session(trace_get=_detail(str(run_id or "run3")), **{"trace/list": summaries})
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            return await _call(tool, domain="automation", item_id=ITEM_ID, run_id=run_id)

    @pytest.mark.asyncio
    async def test_summary_timestamp_object_selects_recent_runs(self, mock_mcp):
        data = await self._response(mock_mcp, [_summary("run3", _ts(hour=11))])
        assert data["success"] is True
        assert data["selected_run_ids"] == ["run3"]

    @pytest.mark.asyncio
    async def test_running_trace_without_finish_is_accepted(self, mock_mcp):
        running = {"start": _ts(hour=11)["start"], "finish": None}
        session = _ok_session(
            trace_get=_detail("run3", state="running", timestamp=running),
            **{"trace/list": [_summary("run3", running, state="running")]},
        )
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID)
        assert data["success"] is True
        assert data["evidence"][0]["timestamp"]["finish"] is None

    @pytest.mark.asyncio
    async def test_offsets_are_normalized_to_utc(self, mock_mcp):
        offset = {"start": "2026-11-27T13:00:00.123456+02:00", "finish": None}
        session = _ok_session(
            trace_get=_detail("run3", timestamp=offset),
            **{"trace/list": [_summary("run3", offset)]},
        )
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID)
        assert data["evidence"][0]["timestamp"]["start"] == "2026-11-27T11:00:00.123456+00:00"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "timestamp",
        [
            {"start": "not-a-date", "finish": None},
            {"start": 1764237600.0, "finish": None},
            {"start": "2026-11-27T11:00:00", "finish": None},
            {"start": "0001-01-01T00:00:00+01:00", "finish": None},
            {"finish": "2026-11-27T11:00:01.000000+00:00"},
            "2026-11-27T11:00:00+00:00",
            None,
        ],
    )
    async def test_summary_without_an_official_start_is_malformed(self, mock_mcp, timestamp):
        data = await self._response(mock_mcp, [_summary("run3", timestamp)])
        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_MALFORMED"

    @pytest.mark.asyncio
    async def test_detail_without_an_official_start_is_malformed_for_an_explicit_run(
        self, mock_mcp
    ):
        session = _ok_session(trace_get=_detail("run2", timestamp={"start": 1764237600.0}))
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID, run_id="run2")
        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_MALFORMED"


class TestErrorClassification:
    async def _call_with_session(self, mock_mcp, outcomes, **kwargs):
        session = FakeSession(outcomes)
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            return await _call(tool, domain="automation", item_id=ITEM_ID, **kwargs)

    @pytest.mark.asyncio
    async def test_auth_rejection_is_unauthorized(self, mock_mcp):
        data = await self._call_with_session(
            mock_mcp,
            {
                "get_config": {"version": HA_VERSION},
                "trace/list": WebSocketAuthError("rejected"),
            },
        )
        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_UNAUTHORIZED"

    @pytest.mark.asyncio
    async def test_remote_unauthorized_is_unauthorized(self, mock_mcp):
        data = await self._call_with_session(
            mock_mcp,
            {
                "get_config": {"version": HA_VERSION},
                "trace/list": WebSocketRemoteError("unauthorized", "user not admin"),
            },
        )
        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_UNAUTHORIZED"

    @pytest.mark.asyncio
    async def test_deadline_is_deadline_exceeded(self, mock_mcp):
        data = await self._call_with_session(
            mock_mcp,
            {
                "get_config": {"version": HA_VERSION},
                "trace/list": WebSocketDeadlineError("slow"),
            },
        )
        assert data["success"] is False
        assert data["error"]["code"] == "DEADLINE_EXCEEDED"

    @pytest.mark.asyncio
    async def test_oversized_frame_is_oversized(self, mock_mcp):
        data = await self._call_with_session(
            mock_mcp,
            {
                "get_config": {"version": HA_VERSION},
                "trace/list": WebSocketOversizedError("huge"),
            },
        )
        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_OVERSIZED"

    @pytest.mark.asyncio
    async def test_malformed_list_is_malformed(self, mock_mcp):
        data = await self._call_with_session(
            mock_mcp,
            {
                "get_config": {"version": HA_VERSION},
                "trace/list": {"unexpected": "shape"},
            },
        )
        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_MALFORMED"

    @pytest.mark.asyncio
    async def test_malformed_summary_entries_are_malformed(self, mock_mcp):
        data = await self._call_with_session(
            mock_mcp,
            {
                "get_config": {"version": HA_VERSION},
                "trace/list": [{"run_id": 7, "item_id": None}],
            },
        )
        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_MALFORMED"

    @pytest.mark.asyncio
    async def test_missing_ha_version_is_malformed(self, mock_mcp):
        data = await self._call_with_session(
            mock_mcp,
            {
                "get_config": {"unexpected": True},
                "trace/list": _list_payload(),
            },
        )
        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_MALFORMED"

    @pytest.mark.asyncio
    async def test_explicit_run_get_failure_is_unavailable(self, mock_mcp):
        data = await self._call_with_session(
            mock_mcp,
            {
                "get_config": {"version": HA_VERSION},
                "trace/list": _list_payload(),
                "trace/get": WebSocketDeadlineError("slow"),
            },
            run_id="run2",
        )
        assert data["success"] is False
        assert data["error"]["code"] == "DEADLINE_EXCEEDED"

    @pytest.mark.asyncio
    async def test_malformed_detail_for_explicit_run_is_malformed(self, mock_mcp):
        data = await self._call_with_session(
            mock_mcp,
            {
                "get_config": {"version": HA_VERSION},
                "trace/list": _list_payload(),
                "trace/get": ["not", "a", "dict"],
            },
            run_id="run2",
        )
        assert data["success"] is False
        assert data["error"]["code"] == "TRACE_MALFORMED"

    @pytest.mark.asyncio
    async def test_recent_read_stops_after_first_success_when_deadline_expires(self, mock_mcp):
        calls = 0

        def detail_for(payload):
            nonlocal calls
            calls += 1
            if calls == 1:
                return _detail(str(payload["run_id"]))
            raise WebSocketDeadlineError("invocation deadline expired")

        session = _ok_session(trace_get=detail_for)
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID, limit=3)

        assert data["success"] is False
        assert data["error"]["code"] == "DEADLINE_EXCEEDED"
        assert calls == 2

    @pytest.mark.asyncio
    async def test_all_multi_run_get_deadlines_are_deadline_exceeded(self, mock_mcp):
        outcomes: dict[str, Any] = {
            "get_config": {"version": HA_VERSION},
            "trace/list": _list_payload(),
            "trace/get": WebSocketDeadlineError("slow"),
        }
        data = await self._call_with_session(mock_mcp, outcomes)
        assert data["success"] is False
        assert data["error"]["code"] == "DEADLINE_EXCEEDED"


class TestRedactionBounds:
    async def _response(self, mock_mcp, detail, **kwargs):
        session = _ok_session(trace_get=detail, **{"trace/list": [_summary("run9", _ts(hour=11))]})
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            return await _call(tool, domain="automation", item_id=ITEM_ID, **kwargs)

    @pytest.mark.asyncio
    async def test_raw_trace_and_config_are_never_returned(self, mock_mcp):
        data = await self._response(mock_mcp, _detail("run9"))
        assert data["success"] is True
        for forbidden in ("config", "trace", "blueprint_inputs"):
            assert forbidden not in data
            assert all(forbidden not in evidence for evidence in data["evidence"])

    @pytest.mark.asyncio
    async def test_changed_variables_are_bounded(self, mock_mcp):
        detail = _detail("run9", variables=0)
        detail["trace"]["action/1"] = [
            {
                "changed_variables": {
                    f"var_{index}": f"value-{index}"
                    for index in range(MAX_CHANGED_VARIABLE_ENTRIES + 20)
                },
                "error": None,
            }
        ]
        data = await self._response(mock_mcp, detail)
        evidence = data["evidence"][0]
        variables = evidence["changed_variables"]
        assert len(variables) == MAX_CHANGED_VARIABLE_ENTRIES
        assert variables[-1]["truncated"] is True

    @pytest.mark.asyncio
    async def test_changed_variable_values_are_never_returned(self, mock_mcp):
        detail = _detail("run9", variables=0)
        detail["trace"]["action/1"] = [
            {
                "changed_variables": {
                    "password": CANARY,
                    "nested": {"token": CANARY},
                    "trigger": {"to_state": {"attributes": {"pin": CANARY}}},
                },
                "error": None,
            }
        ]
        data = await self._response(mock_mcp, detail)
        evidence = data["evidence"][0]
        names = [entry["variable"] for entry in evidence["changed_variables"]]
        # Names are kept (they identify what changed at which node); values never are.
        assert {"password", "nested", "trigger"} <= set(names)
        assert all(set(entry) == {"node", "variable"} for entry in evidence["changed_variables"])
        assert CANARY not in json.dumps(data)

    @pytest.mark.asyncio
    async def test_variable_names_are_bounded(self, mock_mcp):
        long_name = "v" * (MAX_VARIABLE_NAME_CHARS + 200) + CANARY
        detail = _detail("run9", variables=0)
        detail["trace"]["action/1"] = [{"changed_variables": {long_name: "x"}, "error": None}]
        data = await self._response(mock_mcp, detail)
        entry = data["evidence"][0]["changed_variables"][0]
        assert entry["variable"] == "v" * MAX_VARIABLE_NAME_CHARS
        assert entry["name_truncated"] is True
        assert CANARY not in json.dumps(data)

    @pytest.mark.asyncio
    async def test_error_summaries_are_bounded(self, mock_mcp):
        detail = _detail("run9", variables=0)
        detail["trace"] = {
            f"action/{index}": [{"error": f"boom-{index}", "changed_variables": {}}]
            for index in range(MAX_ERRORS + 10)
        }
        data = await self._response(mock_mcp, detail)
        evidence = data["evidence"][0]
        assert len(evidence["errors"]) == MAX_ERRORS
        assert evidence["errors_truncated"] is True

    @pytest.mark.asyncio
    async def test_error_text_is_never_inferred_or_returned(self, mock_mcp):
        # Home Assistant serializes only the exception message. A class-looking token
        # inside that message is not a reliable type, so nothing is inferred from it.
        detail = _detail("run9", variables=0)
        detail["trace"]["action/1"][0]["error"] = f"ValueError: {CANARY} for light.kitchen"
        detail["trace"]["action/0"] = [{"changed_variables": {}, "error": " boom"}]
        detail["error"] = f"Encountered BoilerOfflineError while reading {CANARY}"
        data = await self._response(mock_mcp, detail)
        evidence = data["evidence"][0]
        assert evidence["errors"] == [{"node": "action/0"}, {"node": "action/1"}]
        assert evidence["run_error"] is True
        assert evidence["errors_truncated"] is False
        assert CANARY not in json.dumps(data)
        assert "ValueError" not in json.dumps(data)
        assert "BoilerOfflineError" not in json.dumps(data)

    @pytest.mark.asyncio
    async def test_trigger_summary_is_bounded(self, mock_mcp):
        detail = _detail("run9")
        detail["trigger"] = {"blob": "x" * 5000, "to_state": {"pin": CANARY}}
        data = await self._response(mock_mcp, detail)
        evidence = data["evidence"][0]
        assert evidence["trigger"]["truncated"] is True
        assert CANARY not in json.dumps(data)

    @pytest.mark.asyncio
    async def test_long_string_trigger_is_bounded(self, mock_mcp):
        detail = _detail("run9")
        detail["trigger"] = "x" * 5000
        data = await self._response(mock_mcp, detail)
        assert data["evidence"][0]["trigger"] == {
            "summary": "x" * MAX_TRIGGER_CHARS,
            "truncated": True,
        }

    @pytest.mark.asyncio
    async def test_short_string_trigger_is_returned_unchanged(self, mock_mcp):
        data = await self._response(mock_mcp, _detail("run9"))
        assert data["evidence"][0]["trigger"] == "time pattern"


class TestIndependentLimits:
    async def _response(self, mock_mcp, detail):
        session = _ok_session(trace_get=detail, **{"trace/list": [_summary("run9", _ts(hour=11))]})
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            return await _call(tool, domain="automation", item_id=ITEM_ID)

    @pytest.mark.asyncio
    async def test_variable_quota_does_not_stop_action_and_error_collection(self, mock_mcp):
        detail = _detail("run9", variables=0)
        detail["trace"] = {
            "action/0": [
                {
                    "changed_variables": {
                        f"var_{index}": f"value-{index}"
                        for index in range(MAX_CHANGED_VARIABLE_ENTRIES + 1)
                    },
                    "error": None,
                }
            ],
            "action/1": [{"changed_variables": {}, "error": "ValueError: first"}],
            "action/2": [{"changed_variables": {}, "error": "TypeError: second"}],
        }
        data = await self._response(mock_mcp, detail)
        assert data["success"] is True
        evidence = data["evidence"][0]
        assert len(evidence["changed_variables"]) == MAX_CHANGED_VARIABLE_ENTRIES
        assert evidence["variables_truncated"] is True
        assert evidence["actions"] == ["action/0", "action/1", "action/2"]
        assert evidence["actions_truncated"] is False
        assert evidence["errors"] == [{"node": "action/1"}, {"node": "action/2"}]
        assert evidence["errors_truncated"] is False

    @pytest.mark.asyncio
    async def test_actions_are_bounded(self, mock_mcp):
        detail = _detail("run9", variables=0)
        detail["trace"] = {
            f"action/{index}": [{"changed_variables": {}, "error": None}]
            for index in range(MAX_ACTIONS + 5)
        }
        data = await self._response(mock_mcp, detail)
        evidence = data["evidence"][0]
        assert len(evidence["actions"]) == MAX_ACTIONS
        assert evidence["actions_truncated"] is True


class TestEvidenceDigest:
    async def _digest(self, mock_mcp, detail_state=None, now=NOW, detail_getter=None):
        outcomes: dict[str, Any] = {
            "get_config": {"version": HA_VERSION},
            "trace/list": _list_payload(),
            "trace/get": lambda payload: _detail(str(payload["run_id"])),
        }
        if detail_state is not None:
            outcomes["trace/get"] = lambda payload: {
                **_detail(str(payload["run_id"])),
                "state": detail_state,
            }
        if detail_getter is not None:
            outcomes["trace/get"] = detail_getter
        session = FakeSession(outcomes)
        with (
            patch("tools.traces._now_utc", return_value=now),
            patch("tools.traces._open_session", return_value=session),
        ):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID, limit=2)
        return data["evidence_digest"], data

    @pytest.mark.asyncio
    async def test_digest_is_stable_for_identical_data(self, mock_mcp):
        first_digest, _ = await self._digest(mock_mcp)
        second_digest, _ = await self._digest(mock_mcp)
        assert first_digest == second_digest
        assert first_digest.startswith("sha256:")

    @pytest.mark.asyncio
    async def test_digest_changes_with_data(self, mock_mcp):
        first_digest, _ = await self._digest(mock_mcp)
        second_digest, _ = await self._digest(mock_mcp, detail_state="running")
        assert first_digest != second_digest

    @pytest.mark.asyncio
    async def test_digest_ignores_the_request_time(self, mock_mcp):
        # Two real reads of the same retained runs at different wall-clock times.
        first_digest, first = await self._digest(mock_mcp, now=NOW)
        second_digest, second = await self._digest(mock_mcp, now=NOW + timedelta(minutes=5))
        assert first["requested_utc_window"] != second["requested_utc_window"]
        assert [run["run_id"] for run in first["evidence"]] == ["run3", "run2"]
        assert [run["run_id"] for run in second["evidence"]] == ["run3", "run2"]
        assert first_digest == second_digest

    @pytest.mark.asyncio
    async def test_digest_covers_the_evidence_the_client_receives(self, mock_mcp):

        def projection(trigger: str):
            return lambda payload: {**_detail(str(payload["run_id"])), "trigger": trigger}

        first, first_data = await self._digest(
            mock_mcp, detail_getter=projection(f"token=alpha {CANARY}")
        )
        second, second_data = await self._digest(
            mock_mcp, detail_getter=projection(f"token=beta {CANARY}")
        )
        # The credential sanitizer makes both projections identical before they leave,
        # so a digest of the unsanitized projection would claim a difference that the
        # client cannot see.
        assert first_data["evidence"] == second_data["evidence"]
        assert "[REDACTED]" in first_data["evidence"][0]["trigger"]
        assert first == second

    @pytest.mark.asyncio
    async def test_digest_scope_is_the_returned_evidence_not_the_request_kind(self, mock_mcp):
        async def call(**kwargs):
            session = _ok_session()
            with patch("tools.traces._open_session", return_value=session):
                tool = _register(mock_mcp)
                return await _call(tool, domain="automation", item_id=ITEM_ID, **kwargs)

        explicit = await call(run_id="run3")
        recent = await call(limit=1)
        assert [run["run_id"] for run in explicit["evidence"]] == ["run3"]
        assert [run["run_id"] for run in recent["evidence"]] == ["run3"]
        assert explicit["evidence_digest"] == recent["evidence_digest"]


class TestToolExecution:
    @pytest.mark.asyncio
    async def test_unexpected_exception_fails_closed(self, mock_mcp):
        with patch(
            "tools.traces._do_get_automation_execution_evidence",
            side_effect=RuntimeError("boom"),
        ):
            tool = _register(mock_mcp)
            result = tool(domain="automation", item_id=ITEM_ID)
            if inspect.isawaitable(result):
                result = await result
        data = json.loads(result)
        assert data["success"] is False
        assert "boom" in data["error"]

    @pytest.mark.asyncio
    async def test_registration_exposes_the_tool(self, mock_mcp):
        register_traces_tools(mock_mcp, "http://localhost:8123", "token")
        assert "get_automation_execution_evidence" in mock_mcp._tools

    @pytest.mark.asyncio
    async def test_tool_callback_is_synchronous_so_collection_runs_off_the_event_loop(
        self, mock_mcp
    ):
        # A synchronous callback is what routes the blocking WebSocket work through the
        # bounded worker path in tools/operations.py.
        assert not inspect.iscoroutinefunction(_register(mock_mcp))

    @pytest.mark.asyncio
    async def test_slow_backend_does_not_stall_the_shared_event_loop(self, mock_mcp):
        from fastmcp import Client, FastMCP

        from tools.manifests import get_all_manifests, set_active_tools
        from tools.operations import OperationMCPAdapter, OperationRegistry

        name = "get_automation_execution_evidence"
        raw_tool = _register(mock_mcp)
        set_active_tools(set(get_all_manifests(active_only=True)) | {name})
        session = SlowFakeSession(
            {
                "get_config": {"version": HA_VERSION},
                "trace/list": [_summary("run3", _ts(hour=11))],
                "trace/get": _detail("run3"),
            }
        )
        loop = asyncio.get_running_loop()
        stalls: list[float] = []

        async def measure() -> None:
            while True:
                started = loop.time()
                await asyncio.sleep(0.01)
                stalls.append(loop.time() - started - 0.01)

        # Dispatch through FastMCP exactly as a real client does; the registry wrapper is
        # never called by the test itself.
        server = FastMCP("trace-dispatch-test")
        OperationMCPAdapter(server, OperationRegistry()).tool()(raw_tool)
        with patch("tools.traces._open_session", return_value=session):
            async with Client(server) as client:
                ticker = asyncio.create_task(measure())
                try:
                    result = await client.call_tool(
                        name, {"domain": "automation", "item_id": ITEM_ID}
                    )
                finally:
                    ticker.cancel()
        assert json.loads(result.content[0].text)["success"] is True
        # Signal separation: a blocked loop yields ~0 ticker wakes for the
        # whole ~0.9 s of blocking commands, while a free loop yields dozens
        # even on a slow runner. The stall threshold stays below one 0.3 s
        # blocking command, but tolerates runner jitter far better than the
        # old 0.2 s cap.
        assert len(stalls) >= 20, (
            "the event loop barely ran during trace collection: "
            f"{len(stalls)} wakes for ~0.9 s of blocking commands"
        )
        assert max(stalls) < 0.25, "trace collection blocked the shared event loop"


class TestSharedCollectorWindowContract:
    """The shared collector separates the legacy lookback from the exact window."""

    def _session(self):
        inside = {"start": (NOW - timedelta(minutes=1)).isoformat(), "finish": None}
        outside = {"start": (NOW + timedelta(minutes=1)).isoformat(), "finish": None}
        detail = _detail("run1")
        detail["timestamp"] = outside
        return _ok_session(trace_get=detail, **{"trace/list": [_summary("run1", inside)]})

    def test_strict_window_rejects_a_detail_start_outside_the_window(self):
        with patch("tools.traces._open_session", return_value=self._session()):
            result = traces_module.collect_execution_evidence(
                "automation",
                ITEM_ID,
                None,
                NOW - timedelta(hours=2),
                NOW,
                5,
                "http://localhost:8123",
                "token",
                strict_window=True,
            )

        assert result["success"] is False
        assert result["error_code"] == "TRACE_WINDOW_MISMATCH"

    def test_legacy_lookback_still_accepts_the_same_detail(self):
        with patch("tools.traces._open_session", return_value=self._session()):
            result = traces_module.collect_execution_evidence(
                "automation",
                ITEM_ID,
                None,
                NOW - timedelta(hours=2),
                NOW,
                5,
                "http://localhost:8123",
                "token",
            )

        assert result["success"] is True
        assert result["response"]["evidence"][0]["run_id"] == "run1"

    @pytest.mark.asyncio
    async def test_public_hours_validation_order_is_unchanged(self, mock_mcp):
        tool = _register(mock_mcp)

        data = await _call(tool, domain="automation", item_id=ITEM_ID, hours=0, limit=0)

        assert data["success"] is False
        assert data["error"]["code"] == "INVALID_ARGUMENTS"
        assert "hours must be" in data["error"]["message"]

    @pytest.mark.asyncio
    async def test_public_no_runs_message_keeps_its_hours_wording(self, mock_mcp):
        session = _ok_session(trace_get=_detail("run3"), **{"trace/list": []})
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID, hours=12)

        assert data["success"] is False
        assert "in the last 12 hours" in data["error"]["message"]


class TestBackendIdentifierBounds:
    """Backend run identifiers cannot bypass the bounded response contract."""

    def test_oversized_list_run_id_is_malformed_without_echo(self):
        summary = _summary("a" * 200, _ts())
        session = _ok_session(trace_get=_detail("run3"), **{"trace/list": [summary]})

        with patch("tools.traces._open_session", return_value=session):
            result = traces_module.collect_execution_evidence(
                "automation",
                ITEM_ID,
                None,
                NOW - timedelta(hours=2),
                NOW,
                5,
                "http://localhost:8123",
                "token",
                strict_window=True,
            )

        assert result["success"] is False
        assert result["error_code"] == "TRACE_MALFORMED"
        assert "a" * 200 not in str(result)

    @pytest.mark.asyncio
    async def test_public_tool_rejects_an_oversized_detail_run_id(self, mock_mcp):
        detail = _detail("b" * 200)
        summary = _summary("b" * 200, _ts())
        session = _ok_session(trace_get=detail, **{"trace/list": [summary]})
        with patch("tools.traces._open_session", return_value=session):
            tool = _register(mock_mcp)
            data = await _call(tool, domain="automation", item_id=ITEM_ID)

        assert data["success"] is False
        assert "b" * 200 not in json.dumps(data)

    @pytest.mark.parametrize("control", ["\x7f", "\u0080", "\u009f"])
    def test_unicode_control_characters_are_rejected(self, control):
        run_id = f"run{control}1"
        summary = _summary(run_id, _ts())
        session = _ok_session(trace_get=_detail(run_id), **{"trace/list": [summary]})

        with patch("tools.traces._open_session", return_value=session):
            result = traces_module.collect_execution_evidence(
                "automation",
                ITEM_ID,
                None,
                NOW - timedelta(hours=2),
                NOW,
                5,
                "http://localhost:8123",
                "token",
                strict_window=True,
            )

        assert result["success"] is False
        assert result["error_code"] == "TRACE_MALFORMED"
        assert result["message"] == "trace/list entry has a malformed run_id"
        assert result["suggestion"] is None

    def test_detail_projector_enforces_the_identity_bound_independently(self):
        detail = _detail("run1")
        detail["run_id"] = "c" * 200

        with pytest.raises(traces_module._TraceFailure) as raised:
            traces_module._project_evidence("automation", ITEM_ID, detail)

        assert raised.value.code == "TRACE_MALFORMED"
