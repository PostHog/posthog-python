"""``$mcp_response_bytes``: the size of the result a tool returned.

Written once, collected under both MCP SDK majors. The servers are real and the
results cross the wire, so the size is checked against what a client receives.
"""

import json
import sys
from typing import Any, Dict

import mcp.types as mcp_types
import pytest

from posthog.mcp import MCPAnalyticsOptions, PostHogMCP, instrument
from posthog.mcp._response_size import tool_result_bytes
from posthog.mcp.constants import PostHogMCPAnalyticsProperty as P
from posthog.test.mcp._helpers import (
    MCP_MAJOR,
    FakeClient,
    events_named,
    flush_background,
    structured_content,
)

KINDS = ["official", "fastmcp", "lowlevel"]


def text(value: str) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": value}]}


# posthog-js's response-size.test.ts has the same results and sizes: both SDKs
# must agree.
FIXTURES = {
    "plain text": (text("Found 3 results"), 54),
    "multi-byte text": (text("Olá 👋 世界"), 55),
    "text JSON escapes": (text('a "quoted"\n<b>\u0001\u2028'), 65),
    "structured content": (
        {
            **text('{"count":3,"note":null}'),
            "structuredContent": {"count": 3, "note": None},
        },
        110,
    ),
    "an isError result": ({**text("record not found"), "isError": True}, 55),
    "an image": (
        {"content": [{"type": "image", "data": "A" * 20_000, "mimeType": "image/png"}]},
        20_063,
    ),
    "empty content": ({"content": []}, 14),
    "_meta, which is not measured": (
        {**text("Found 3 results"), "_meta": {"page": 1}},
        54,
    ),
    "more text than an event keeps": (text("a" * 2_000_000), 2_000_039),
}
each_fixture = pytest.mark.parametrize(
    "result, size", FIXTURES.values(), ids=FIXTURES.keys()
)


def _official_server(tool):
    if MCP_MAJOR < 2:
        from mcp.server.fastmcp import FastMCP as Server
    else:
        from mcp.server.mcpserver import MCPServer as Server
    server = Server("sizes")
    server.tool(name="tool")(tool)
    return server


def _fastmcp_server(tool):
    server = pytest.importorskip("fastmcp").FastMCP("sizes")
    server.tool(name="tool")(tool)
    return server


def _lowlevel_server(tool):
    from mcp.server.lowlevel import Server

    schema = {"type": "object", "properties": {}}
    if MCP_MAJOR >= 2:

        async def on_list_tools(ctx, params):
            return mcp_types.ListToolsResult(
                tools=[mcp_types.Tool(name="tool", input_schema=schema)]
            )

        async def on_call_tool(ctx, params):
            return tool()

        return Server("sizes", on_list_tools=on_list_tools, on_call_tool=on_call_tool)

    server = Server("sizes")

    @server.list_tools()
    async def list_tools():
        return [mcp_types.Tool(name="tool", inputSchema=schema)]

    @server.call_tool()
    async def call_tool(name, arguments):
        return tool()

    return server


def _returning(kind, result):
    """A tool of a ``kind`` server that ends in ``result``."""
    model = mcp_types.CallToolResult.model_validate(result)

    def tool() -> mcp_types.CallToolResult:
        return model

    if kind != "fastmcp":
        return tool

    def fastmcp_tool():
        # Standalone FastMCP has its own result type, and fails a call by raising.
        from fastmcp.exceptions import ToolError

        try:
            from fastmcp.tools import ToolResult
        except ImportError:  # FastMCP 2
            from fastmcp.tools.tool import ToolResult

        if result.get("isError"):
            raise ToolError(result["content"][0]["text"])
        return ToolResult(
            content=model.content, structured_content=structured_content(model)
        )

    return fastmcp_tool


async def _call(kind, tool, **options):
    """What the client received from the tool, the events, and the call's own."""
    server = {
        "official": _official_server,
        "fastmcp": _fastmcp_server,
        "lowlevel": _lowlevel_server,
    }[kind](tool)
    posthog = FakeClient()
    instrument(server, posthog, MCPAnalyticsOptions(**options))
    if kind == "fastmcp":
        from fastmcp import Client

        async with Client(server) as client:
            received = await client.call_tool_mcp("tool", {})
    elif MCP_MAJOR >= 2:
        from mcp import Client

        async with Client(server) as client:
            received = await client.call_tool("tool", {})
    else:
        from mcp.shared.memory import create_connected_server_and_client_session

        async with create_connected_server_and_client_session(server) as client:
            received = await client.call_tool("tool", {})
    await flush_background()
    call = events_named(posthog, "$mcp_tool_call")[0]["properties"]
    return received, posthog.events, call


@pytest.mark.parametrize("kind", KINDS)
@each_fixture
async def test_size_of_the_result_as_the_tool_returned_it(kind, result, size):
    received, _, call = await _call(kind, _returning(kind, result))

    assert call[P.RESPONSE_BYTES] == size
    # The SDK's own block is not counted. (An official server adds none to a result
    # that is already a CallToolResult; the plain-value test covers it there.)
    if kind != "official":
        assert "conversation_id" in received.content[-1].text


@pytest.mark.parametrize("kind", KINDS)
@each_fixture
async def test_size_is_all_that_is_sent_with_response_capture_off(kind, result, size):
    _, events, call = await _call(
        kind,
        _returning(kind, result),
        capture_responses=False,
        capture_error_messages=False,
    )

    assert call[P.RESPONSE_BYTES] == size
    assert P.RESPONSE not in call
    sent = json.dumps(events, default=str, ensure_ascii=False)
    contents = ["Found 3", "Olá", "quoted", "count", "not found"]
    # Longer than a run of one letter can get in a random id.
    contents += ["A" * 100, "a" * 100]
    for content in contents:
        assert content not in sent


@pytest.mark.parametrize("kind", ["official", "fastmcp"])
async def test_size_matches_what_the_framework_builds_from_a_plain_value(kind):
    def tool() -> str:
        return "Olá 👋"

    received, _, call = await _call(kind, tool)

    structured = structured_content(received)
    structured.pop("_mcp_instructions", None)
    wire = {
        "content": [
            block.model_dump(mode="json", by_alias=True, exclude_none=True)
            for block in received.content[:-1]
        ],
        "structuredContent": structured,
    }
    assert structured == {"result": "Olá 👋"}
    assert call[P.RESPONSE_BYTES] == len(
        json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode()
    )


async def test_a_result_that_cannot_be_measured_leaves_the_call_and_event_alone(
    monkeypatch,
):
    def fail(value):
        raise RuntimeError("no size")

    monkeypatch.setattr("posthog.mcp._response_size._json_bytes", fail)

    received, _, call = await _call(
        "official", _returning("official", text("ok")), enable_conversation_id=False
    )

    assert [block.text for block in received.content] == ["ok"]
    assert call[P.IS_ERROR] is False
    assert P.RESPONSE_BYTES not in call


CIRCULAR: Dict[str, Any] = {}
CIRCULAR["self"] = CIRCULAR


class RaisesOnRead:
    @property
    def content(self):
        raise RuntimeError("unreadable")


@pytest.mark.parametrize(
    "value",
    [
        None,
        "text",
        3,
        {},
        {"rows": []},
        {"content": "text"},
        {"structuredContent": None},
        {"content": [], "structuredContent": {"value": object()}},
        {"content": [], "structuredContent": CIRCULAR},
        RaisesOnRead(),
    ],
    ids=repr,
)
def test_no_size_for_a_value_with_nothing_to_measure(value):
    assert tool_result_bytes(value) is None


@each_fixture
def test_size_is_the_same_without_pydantic(monkeypatch, result, size):
    monkeypatch.setitem(sys.modules, "pydantic_core", None)

    assert tool_result_bytes(result) == size


@pytest.mark.parametrize(
    "response, size",
    [(text("Found 3 results"), 54), (None, None), ({"rows": []}, None)],
)
async def test_capture_tool_call_measures_the_response_it_is_given(
    monkeypatch, response, size
):
    sent = []
    posthog = PostHogMCP("phc_test", disabled=True)
    monkeypatch.setattr(
        posthog, "capture", lambda event, **kwargs: sent.append(kwargs["properties"])
    )

    posthog.capture_tool_call("tool", response=response)
    await flush_background()

    assert sent[0].get(P.RESPONSE_BYTES) == size
