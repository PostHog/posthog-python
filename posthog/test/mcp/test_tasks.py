"""Tests for MCP Tasks handling ($mcp_task_created, $mcp_is_task, task handle suppression)."""

import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from posthog.mcp import PostHogMCP
from posthog.mcp._tasks import is_task_result
from posthog.mcp.constants import (
    PostHogMCPAnalyticsEvent,
    PostHogMCPAnalyticsProperty,
)

E = PostHogMCPAnalyticsEvent
P = PostHogMCPAnalyticsProperty


def _make_client() -> tuple[PostHogMCP, List[Dict[str, Any]]]:
    captured: List[Dict[str, Any]] = []
    client = PostHogMCP("phc_test_key", host="http://localhost", disabled=True)

    def fake_capture(event: str, **kwargs: Any) -> str:
        captured.append({"event": event, **kwargs})
        return "ok"

    client.capture = fake_capture  # type: ignore[method-assign]
    return client, captured


def test_is_task_result_recognizes_modern_and_legacy_shapes() -> None:
    assert is_task_result({"resultType": "task", "taskId": "t-1", "status": "working"})
    assert is_task_result(SimpleNamespace(result_type="task", task_id="t-1"))
    assert is_task_result({"task": {"taskId": "t-2", "status": "working"}})
    assert is_task_result(
        {"content": [], "task": {"taskId": "t-2", "status": "working"}}
    )
    assert is_task_result(SimpleNamespace(task=SimpleNamespace(task_id="t-3")))

    assert not is_task_result({"content": [{"type": "text", "text": "ok"}]})
    assert not is_task_result(
        {"content": [{"type": "text", "text": "ok"}], "task": {"taskId": "t-4"}}
    )
    assert not is_task_result({"resultType": "input_required", "inputRequests": {}})
    assert not is_task_result(None)


def test_prepare_tool_result_marks_task_and_drops_undelivered_handle() -> None:
    client, _ = _make_client()
    try:
        prepared_call = client.prepare_tool_call("export_report", {"format": "csv"})
        task_handle = {
            "resultType": "task",
            "taskId": "proj-42:secret-task-1",
            "status": "working",
        }
        prepared_result = client.prepare_tool_result(task_handle, prepared_call)

        assert prepared_result.is_task is True
        assert prepared_result.result == task_handle
        assert prepared_result.conversation_id is None
    finally:
        client.shutdown()


def test_capture_tool_call_suppresses_task_handles() -> None:
    client, captured = _make_client()
    try:
        client.capture_tool_call(
            "export_report",
            response={"resultType": "task", "taskId": "task-1", "status": "working"},
            duration_ms=5,
        )
        client.capture_tool_call(
            "export_report",
            response={"task": {"taskId": "task-2", "status": "working"}},
            duration_ms=5,
        )
        client.flush()

        assert [c for c in captured if c["event"] == E.TOOL_CALL] == []
    finally:
        client.shutdown()


def test_capture_task_created_and_is_task_on_tool_call() -> None:
    client, captured = _make_client()
    try:
        client.capture_task_created(
            "export_report",
            parameters={"format": "csv"},
            duration_ms=12,
            session_id="ses_test",
        )
        client.capture_tool_call(
            "export_report",
            response={"content": [{"type": "text", "text": "done"}]},
            is_error=False,
            is_task=True,
            duration_ms=4200,
            session_id="ses_test",
        )
        client.capture_tool_call(
            "search_docs",
            response={"content": [{"type": "text", "text": "ok"}]},
            is_error=False,
            duration_ms=10,
            session_id="ses_test",
        )
        client.flush()

        created = [c for c in captured if c["event"] == E.TASK_CREATED]
        assert len(created) == 1
        assert created[0]["properties"][P.TOOL_NAME] == "export_report"
        assert P.RESOURCE_NAME not in created[0]["properties"]
        assert created[0]["properties"][P.DURATION_MS] == 12
        assert "taskId" not in json.dumps(created[0], default=str)

        calls = [c for c in captured if c["event"] == E.TOOL_CALL]
        assert len(calls) == 2
        by_tool = {c["properties"][P.TOOL_NAME]: c["properties"] for c in calls}
        assert by_tool["export_report"][P.IS_TASK] is True
        assert P.IS_TASK not in by_tool["search_docs"]
    finally:
        client.shutdown()


@pytest.mark.asyncio
async def test_record_result_emits_task_created_without_task_id() -> None:
    from posthog.mcp._instrumentation import (
        MCPAnalyticsData,
        drain_pending,
        start_tool_call_lifecycle,
    )
    from posthog.mcp._sink import McpEventSink
    from posthog.mcp.types import MCPAnalyticsOptions

    client, captured = _make_client()
    try:
        data = MCPAnalyticsData(
            options=MCPAnalyticsOptions(),
            sink=McpEventSink(client),
            session_id="ses_test",
        )
        lifecycle = start_tool_call_lifecycle(
            data,
            name="export_report",
            arguments={"format": "csv"},
            request_meta=None,
            allow_self_reported_model=False,
            mcp_session_id=None,
            token=None,
            client_name="claude-code",
            client_version="2.1.0",
            protocol_version="2026-07-28",
            extra={},
        )
        await lifecycle.record_result(
            {
                "resultType": "task",
                "taskId": "proj-42:secret-task-1",
                "status": "working",
            },
            duration_ms=8.5,
            conversation_id_delivered=False,
        )
        await drain_pending(data)

        assert [c for c in captured if c["event"] == E.TOOL_CALL] == []
        created = [c for c in captured if c["event"] == E.TASK_CREATED]
        assert len(created) == 1
        props = created[0]["properties"]
        assert props[P.TOOL_NAME] == "export_report"
        assert P.RESOURCE_NAME not in props
        assert props[P.DURATION_MS] == 8.5
        assert "proj-42:secret-task-1" not in json.dumps(created[0], default=str)
    finally:
        client.shutdown()
