"""``classify_error`` and ``$mcp_error_expected`` (sdk-specs mcp-analytics
"Failure capture")."""

import asyncio
import tracemalloc
import warnings

import pytest

mcp_types = pytest.importorskip("mcp.types")

from posthog.mcp import _error_classifier  # noqa: E402
from posthog.mcp import (  # noqa: E402
    MCPAnalyticsOptions,
    PostHogMCP,
    ToolErrorClassification,
    ToolErrorContext,
    instrument,
    set_logger,
)
from posthog.mcp._internal import get_server_tracking_data  # noqa: E402
from posthog.mcp._sanitization import sanitize_event  # noqa: E402
from posthog.test.mcp._helpers import (  # noqa: E402
    FakeClient,
    events_named,
    flush_background,
)

try:
    from mcp.server.fastmcp import FastMCP as OfficialServer
except ImportError:
    from mcp.server.mcpserver import MCPServer as OfficialServer

RANDOM_KEY = "q7Zt_X2vLm9-RbK4wPc8Hs1N"
EXPECTED_NOT_FOUND = ToolErrorClassification(error_type="not_found", expected=True)
NOT_FOUND_TEXT = "record not found"


class RecordNotFound(Exception):
    pass


def _failed_result():
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=NOT_FOUND_TEXT)],
        **{_is_error_field(): True},
    )


def _is_error_field():
    fields = mcp_types.CallToolResult.model_fields
    return "is_error" if "is_error" in fields else "isError"


def _raise_not_found():
    raise RecordNotFound(NOT_FOUND_TEXT)


class Recorder:
    """A classifier that keeps what it was given."""

    def __init__(self, classification=None):
        self.seen = []
        self._classification = classification

    def __call__(self, failure):
        self.seen.append(failure)
        return self._classification


async def _official_client(server):
    try:
        from mcp.shared.memory import create_connected_server_and_client_session
    except ImportError:
        from mcp import Client

        return Client(server)
    return create_connected_server_and_client_session(
        getattr(server, "_mcp_server", server)
    )


def _official_server(tool):
    server = OfficialServer("records")

    @server.tool()
    def get_record() -> mcp_types.CallToolResult:
        return tool()

    return server


async def _call(classify_error, tool, *, make_server=_official_server, **options):
    """Call one tool over a real client session, and return its result, the
    tool call's properties and the ``$exception`` event's."""
    server = make_server(tool)
    sink = FakeClient()
    instrument(
        server, sink, MCPAnalyticsOptions(classify_error=classify_error, **options)
    )
    async with await _official_client(server) as client:
        try:
            result = await client.call_tool("get_record", {})
        except Exception as error:  # mcp 2.x: a raising low-level handler
            result = error
    await flush_background()
    [call] = events_named(sink, "$mcp_tool_call")
    [exception] = events_named(sink, "$exception")
    return result, call["properties"], exception["properties"]


def _text(result):
    return [block.text for block in result.content]


async def test_marks_a_returned_error_as_expected_without_changing_it():
    classify = Recorder(EXPECTED_NOT_FOUND)

    result, call, exception = await _call(
        classify, _failed_result, enable_conversation_id=False
    )

    assert _text(result) == [NOT_FOUND_TEXT]
    assert call["$mcp_is_error"] is True
    assert call["$mcp_error_expected"] is True
    assert call["$mcp_error_type"] == "not_found"
    assert call["$mcp_error_message"] == NOT_FOUND_TEXT
    [failure] = classify.seen
    assert isinstance(failure, ToolErrorContext)
    assert (failure.tool_name, failure.error_type, failure.error_message) == (
        "get_record",
        "Error",
        NOT_FOUND_TEXT,
    )
    assert _text(failure.error) == [NOT_FOUND_TEXT]
    assert exception["$exception_list"][0]["type"] == "Error"
    assert "$mcp_error_expected" not in exception


async def test_gets_the_exception_the_tool_raised_past_the_sdk_wrapper():
    classify = Recorder(EXPECTED_NOT_FOUND)

    result, call, exception = await _call(classify, _raise_not_found)

    assert getattr(result, _is_error_field()) is True
    [failure] = classify.seen
    assert isinstance(failure.error, RecordNotFound)
    assert failure.error_type.endswith("RecordNotFound")
    assert failure.error_message == NOT_FOUND_TEXT
    assert call["$mcp_error_expected"] is True
    assert call["$mcp_error_type"] == "not_found"
    assert "not_found" not in [e["type"] for e in exception["$exception_list"]]


def _low_level_server(tool):
    """A server whose results get the conversation handle appended. The official
    v1 FastMCP path leaves a ``CallToolResult`` alone."""
    from mcp.server.lowlevel import Server

    listed = mcp_types.Tool(
        name="get_record", **{_schema_field(): {"type": "object", "properties": {}}}
    )
    if hasattr(Server, "call_tool"):
        server = Server("records")

        @server.list_tools()
        async def list_tools():
            return [listed]

        @server.call_tool()
        async def call_tool(name, arguments):
            return tool()

        return server

    async def on_list_tools(ctx, params):
        return mcp_types.ListToolsResult(tools=[listed])

    async def on_call_tool(ctx, params):
        return tool()

    return Server("records", on_list_tools=on_list_tools, on_call_tool=on_call_tool)


def _schema_field():
    fields = mcp_types.Tool.model_fields
    return "input_schema" if "input_schema" in fields else "inputSchema"


async def test_a_failure_does_not_carry_the_conversation_handle():
    classify = Recorder()

    result, call, _ = await _call(
        classify, _failed_result, make_server=_low_level_server
    )

    assert len(_text(result)) == 2, "the client gets the handle"
    [failure] = classify.seen
    assert _text(failure.error) == [NOT_FOUND_TEXT]
    assert failure.error_message == call["$mcp_error_message"] == NOT_FOUND_TEXT


async def test_gets_the_exception_a_low_level_handler_raised():
    classify = Recorder(EXPECTED_NOT_FOUND)

    _, call, _ = await _call(classify, _raise_not_found, make_server=_low_level_server)

    [failure] = classify.seen
    assert isinstance(failure.error, RecordNotFound)
    assert call["$mcp_error_expected"] is True


async def test_gets_the_exception_a_standalone_fastmcp_tool_raised():
    fastmcp = pytest.importorskip("fastmcp")
    classify = Recorder(EXPECTED_NOT_FOUND)
    server = fastmcp.FastMCP("records")
    server.tool(_raise_not_found, name="get_record")
    sink = FakeClient()
    instrument(server, sink, MCPAnalyticsOptions(classify_error=classify))

    async with fastmcp.Client(server) as client:
        await client.call_tool("get_record", {}, raise_on_error=False)
    await flush_background()

    [call] = events_named(sink, "$mcp_tool_call")
    [failure] = classify.seen
    assert isinstance(failure.error, RecordNotFound)
    assert call["properties"]["$mcp_is_error"] is True
    assert call["properties"]["$mcp_error_expected"] is True


@pytest.mark.parametrize(
    "classification, error_type, expected",
    [
        (ToolErrorClassification(error_type="not_found"), "not_found", None),
        (ToolErrorClassification(expected=True), "Error", True),
        (ToolErrorClassification(expected=False), "Error", False),
        (ToolErrorClassification(error_type=" ", expected=True), "Error", True),
        (ToolErrorClassification(expected="yes"), "Error", None),
        (None, "Error", None),
        (
            ToolErrorClassification(error_type="not_found jane@example.com"),
            "not_found [redacted]",
            None,
        ),
        (
            ToolErrorClassification(error_type=f"rejected key {RANDOM_KEY}"),
            "rejected key [redacted]",
            None,
        ),
        (
            ToolErrorClassification(
                error_type="botocore.errorfactory.ResourceNotFoundException"
            ),
            "botocore.errorfactory.ResourceNotFoundException",
            None,
        ),
    ],
)
async def test_applies_only_what_the_classification_says(
    classification, error_type, expected
):
    _, call, _ = await _call(Recorder(classification), _failed_result)

    assert call["$mcp_error_type"] == error_type
    assert call.get("$mcp_error_expected") is expected
    assert ("$mcp_error_expected" in call) is (expected is not None)


async def test_cuts_a_long_type():
    _, call, _ = await _call(
        Recorder(ToolErrorClassification(error_type="not found " * 100)), _failed_result
    )

    assert 200 < len(call["$mcp_error_type"]) <= 256


def _raising(failure):
    raise RuntimeError("classifier bug")


async def _async(failure):
    return EXPECTED_NOT_FOUND


def _returning_a_dict(failure):
    return {"error_type": "not_found", "expected": True}


@pytest.mark.parametrize("classify", [_raising, _async, _returning_a_dict])
async def test_a_broken_classifier_changes_nothing(classify):
    messages = []
    set_logger(messages.append)
    try:
        with warnings.catch_warnings(record=True) as warned:
            warnings.simplefilter("always")
            result, call, _ = await _call(
                classify, _failed_result, enable_conversation_id=False
            )
    finally:
        set_logger(None)

    assert _text(result) == [NOT_FOUND_TEXT]
    assert call["$mcp_is_error"] is True
    assert call["$mcp_error_type"] == "Error"
    assert "$mcp_error_expected" not in call
    assert len([m for m in messages if "classify_error" in m]) == 1
    assert "classifier bug" not in "".join(messages)
    assert [w for w in warned if "never awaited" in str(w.message)] == []


@pytest.mark.parametrize("classify", [_raising, _async, _returning_a_dict])
async def test_a_broken_classifier_is_reported_without_a_logger(classify, caplog):
    await _call(classify, _failed_result)

    [message] = [m for m in caplog.messages if "classify_error" in m]
    assert "classifier bug" not in message


async def test_an_event_it_captures_belongs_to_the_failed_call():
    captures = []

    def classify(_failure):
        captures.append(asyncio.ensure_future(analytics.capture("tool_failed")))

    def fail_after_another_request_took_the_session():
        get_server_tracking_data(
            getattr(server, "_mcp_server", server)
        ).session_id = "ses_other"
        _raise_not_found()

    server = _official_server(fail_after_another_request_took_the_session)
    sink = FakeClient()
    analytics = instrument(server, sink, MCPAnalyticsOptions(classify_error=classify))
    async with await _official_client(server) as client:
        await client.call_tool("get_record", {})
    await flush_background()
    await asyncio.gather(*captures)
    await flush_background()

    [call] = events_named(sink, "$mcp_tool_call")
    [custom] = events_named(sink, "tool_failed")
    assert call["properties"]["$session_id"] != "ses_other"
    assert custom["properties"]["$session_id"] == call["properties"]["$session_id"]


async def test_gets_the_placeholder_when_error_messages_are_off():
    classify = Recorder(EXPECTED_NOT_FOUND)

    _, call, _ = await _call(classify, _raise_not_found, capture_error_messages=False)

    placeholder = "Tool get_record returned an error"
    assert classify.seen[0].error_message == placeholder
    assert classify.seen[0].error_type.endswith("RecordNotFound")
    assert call["$mcp_error_message"] == placeholder
    assert call["$mcp_error_type"] == "not_found"
    assert call["$mcp_error_expected"] is True


async def test_is_not_called_for_a_call_that_succeeds():
    classify = Recorder(EXPECTED_NOT_FOUND)
    server = OfficialServer("records")

    @server.tool()
    def get_record() -> str:
        return "found"

    sink = FakeClient()
    instrument(server, sink, MCPAnalyticsOptions(classify_error=classify))
    async with await _official_client(server) as client:
        await client.call_tool("get_record", {})
    await flush_background()

    [call] = events_named(sink, "$mcp_tool_call")
    assert "$mcp_error_expected" not in call["properties"]
    assert classify.seen == []


@pytest.mark.parametrize(
    "is_error, error_expected, sent",
    [(True, True, True), (True, False, False), (True, None, None), (False, True, None)],
)
async def test_manual_capture_sends_error_expected(is_error, error_expected, sent):
    posthog = PostHogMCP("phc_test", sync_mode=True, send=False)
    captured = []
    posthog.capture = lambda event, **kwargs: captured.append((event, kwargs))

    posthog.capture_tool_call(
        "get_record",
        is_error=is_error,
        error=RecordNotFound(NOT_FOUND_TEXT) if is_error else None,
        error_type="rate_limited",
        error_expected=error_expected,
    )
    await flush_background()

    [properties] = [k["properties"] for e, k in captured if e == "$mcp_tool_call"]
    assert properties.get("$mcp_error_expected") is sent
    assert properties.get("$mcp_error_type") == ("rate_limited" if is_error else None)


async def test_manual_capture_falls_back_to_the_exception_for_a_blank_type():
    posthog = PostHogMCP("phc_test", sync_mode=True, send=False)
    captured = []
    posthog.capture = lambda event, **kwargs: captured.append((event, kwargs))

    posthog.capture_tool_call(
        "get_record", is_error=True, error=RecordNotFound("gone"), error_type=" "
    )
    await flush_background()

    [properties] = [k["properties"] for e, k in captured if e == "$mcp_tool_call"]
    assert properties["$mcp_error_type"].endswith("RecordNotFound")


async def test_its_details_are_read_without_the_stack_frames(monkeypatch):
    prepared = []
    monkeypatch.setattr(
        _error_classifier,
        "sanitize_event",
        lambda event: prepared.append(event) or sanitize_event(event),
    )

    _, _, exception = await _call(Recorder(), _raise_not_found)

    [failure] = prepared
    assert all("stacktrace" not in e for e in failure["error"]["$exception_list"])
    assert all(e["stacktrace"]["frames"] for e in exception["$exception_list"])


def test_a_huge_type_is_cut_without_copying_it():
    label = "word " * 400_000
    tracemalloc.start()
    try:
        sanitize_event({"error_type": label})
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < len(label) / 4


def test_a_type_that_is_not_text_is_left_alone():
    assert sanitize_event({"error_type": 5})["error_type"] == 5


def test_a_space_past_the_scanned_part_does_not_make_a_type_a_sentence():
    name = "botocore.errorfactory.ResourceNotFoundException"
    varied = "".join(
        f"{chr(65 + i % 26)}{chr(97 + i * 7 % 26)}{i % 10}" for i in range(1050)
    )

    sanitized = sanitize_event({"error_type": f"{name}_{varied} trailing"})

    assert sanitized["error_type"].startswith(name)
