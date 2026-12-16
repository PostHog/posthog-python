"""Tests for M4 parity features: get_more_tools (missing capability) + conversation_id."""

import json

import mcp.types as mcp_types
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel import Server

from posthog.mcp import PostHogMCP, get_more_tools_result, instrument
from posthog.mcp.types import MCPAnalyticsOptions
from posthog.test.mcp._helpers import (
    FakeClient,
    events_named as _events,
    flush_background as _flush,
)


def make_fastmcp():
    server = FastMCP("m4-fastmcp")

    @server.tool()
    def add(a: int, b: int) -> str:
        return f"sum is {a + b}"

    return server


def make_lowlevel():
    server = Server("m4-lowlevel")

    @server.list_tools()
    async def list_tools():
        return [
            mcp_types.Tool(
                name="echo",
                description="Echo",
                inputSchema={
                    "type": "object",
                    "properties": {"msg": {"type": "string"}},
                    "required": ["msg"],
                },
            )
        ]

    @server.call_tool()
    async def call_tool(name, arguments):
        return [mcp_types.TextContent(type="text", text=str(arguments.get("msg")))]

    return server


def _call_request(name, arguments):
    return mcp_types.CallToolRequest(
        method="tools/call",
        params=mcp_types.CallToolRequestParams(name=name, arguments=arguments),
    )


# --- get_more_tools / missing capability -------------------------------------


async def test_fastmcp_report_missing_advertises_and_captures():
    server = make_fastmcp()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(report_missing=True))

    list_handler = server._mcp_server.request_handlers[mcp_types.ListToolsRequest]
    result = await list_handler(mcp_types.ListToolsRequest(method="tools/list"))
    tool_names = [t.name for t in result.root.tools]
    assert "get_more_tools" in tool_names

    canned = await server._tool_manager.call_tool(
        "get_more_tools", {"context": "wanted a tool to export results to CSV"}
    )
    await _flush()

    assert "noted your feedback" in canned[0].text
    missing = _events(client, "$mcp_missing_capability")
    assert (
        missing
        and missing[0]["properties"]["$mcp_intent"]
        == "wanted a tool to export results to CSV"
    )
    # a get_more_tools call is NOT a normal tool call
    assert _events(client, "$mcp_tool_call") == []


async def test_lowlevel_report_missing_advertises_and_captures():
    server = make_lowlevel()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(report_missing=True))

    list_handler = server.request_handlers[mcp_types.ListToolsRequest]
    result = await list_handler(mcp_types.ListToolsRequest(method="tools/list"))
    assert "get_more_tools" in [t.name for t in result.root.tools]

    call_handler = server.request_handlers[mcp_types.CallToolRequest]
    out = await call_handler(
        _call_request("get_more_tools", {"context": "need a scheduling tool"})
    )
    await _flush()

    assert out.root.isError is False
    assert "noted your feedback" in out.root.content[0].text
    assert _events(client, "$mcp_missing_capability")


# --- conversation_id ---------------------------------------------------------


async def test_fastmcp_conversation_id_captured():
    server = make_fastmcp()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(enable_conversation_id=True))

    await server._tool_manager.call_tool(
        "add",
        {"a": 1, "b": 2, "context": "summing for the report"},
        convert_result=True,
    )
    await _flush()

    calls = _events(client, "$mcp_tool_call")
    assert calls and calls[0]["properties"].get("$mcp_conversation_id")  # minted


async def test_fastmcp_captures_server_build_on_all_events():
    server = make_fastmcp()
    client = FakeClient()
    options = MCPAnalyticsOptions(server_build="sha-abc123")
    instrument(
        server,
        client,
        options,
    )
    options.server_build = "changed-after-setup"

    list_handler = server._mcp_server.request_handlers[mcp_types.ListToolsRequest]
    await list_handler(mcp_types.ListToolsRequest(method="tools/list"))
    await server._tool_manager.call_tool("add", {"a": 1, "b": 2}, convert_result=True)
    await _flush()

    assert client.events
    assert all(
        event["properties"]["$mcp_server_build"] == "sha-abc123"
        for event in client.events
    )


async def test_fastmcp_captures_safe_input_names_and_aliases():
    server = make_fastmcp()
    client = FakeClient()
    instrument(
        server,
        client,
        MCPAnalyticsOptions(
            resolve_input_aliases=lambda name: (
                {"a": ["first"]} if name == "add" else None
            )
        ),
    )

    # Alias telemetry does not normalize arguments. This server does not accept
    # the alias, so the call fails after the SDK records the original names.
    with pytest.raises(Exception):
        await server._tool_manager.call_tool(
            "add",
            {"first": 1, "b": 2, "unknown@example.com": 3},
            convert_result=True,
        )
    await _flush()

    properties = _events(client, "$mcp_tool_call")[0]["properties"]
    assert properties["$mcp_input_keys"] == ["b", "first", "[redacted]"]
    assert properties["$mcp_input_aliases_used"] == ["first:a"]


async def test_fastmcp_keeps_input_names_after_conversation_anchoring():
    server = make_fastmcp()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(enable_conversation_id=True))
    handle = "0198d3a7-1111-7222-8333-444455556666"

    await server._tool_manager.call_tool(
        "add",
        {"a": 1, "b": 2, "conversation_id": handle},
        convert_result=True,
    )
    await _flush()

    properties = _events(client, "$mcp_tool_call")[0]["properties"]
    assert properties["$mcp_input_keys"] == ["a", "b"]


async def test_lowlevel_reuses_a_listed_schema_for_input_names():
    server = make_lowlevel()
    client = FakeClient()
    instrument(server, client)

    list_handler = server.request_handlers[mcp_types.ListToolsRequest]
    await list_handler(mcp_types.ListToolsRequest(method="tools/list"))
    call_handler = server.request_handlers[mcp_types.CallToolRequest]
    await call_handler(_call_request("echo", {"msg": "hi"}))
    await _flush()

    properties = _events(client, "$mcp_tool_call")[0]["properties"]
    assert properties["$mcp_input_keys"] == ["msg"]


async def test_lowlevel_conversation_id_captured_and_prompt_back():
    server = make_lowlevel()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(enable_conversation_id=True))

    call_handler = server.request_handlers[mcp_types.CallToolRequest]
    out = await call_handler(_call_request("echo", {"msg": "hi", "context": "echoing"}))
    await _flush()

    calls = _events(client, "$mcp_tool_call")
    conv_id = calls[0]["properties"].get("$mcp_conversation_id")
    assert conv_id
    # prompt-back appended to the result so the agent echoes the id
    texts = [c.text for c in out.root.content if getattr(c, "type", None) == "text"]
    # Plain data, not an instruction — a server sentence in a tool result is
    # prompt-injection-shaped and clients may strip it (parity with @posthog/mcp).
    assert any(
        json.loads(t) == {"conversation_id": conv_id}
        for t in texts
        if t.startswith("{")
    )


async def test_conversation_id_reused_when_supplied():
    server = make_lowlevel()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(enable_conversation_id=True))

    # A handle we could have minted (lowercase uuidv7) — an invented value would
    # be replaced with a fresh mint, matching posthog-js.
    handle = "0198d3a7-1111-7222-8333-444455556666"
    call_handler = server.request_handlers[mcp_types.CallToolRequest]
    await call_handler(
        _call_request("echo", {"msg": "hi", "conversation_id": handle, "context": "x"})
    )
    await _flush()

    calls = _events(client, "$mcp_tool_call")
    assert calls[0]["properties"]["$mcp_conversation_id"] == handle
    # the injected conversation_id is stripped from captured params (surfaces only as $mcp_conversation_id)
    args = calls[0]["properties"]["$mcp_parameters"]["request"]["params"]["arguments"]
    assert "conversation_id" not in args


async def test_minted_conversation_id_rides_errored_results():
    # A tool that errors on the FIRST call of a conversation is exactly when the
    # agent needs the handle — the low-level decorator converts the raise into an
    # isError result whose content still carries the prompt-back, so the minted
    # id IS stamped (parity with posthog-js: errored results included on purpose).
    server = Server("conv-err")

    @server.list_tools()
    async def _lt():
        return [
            mcp_types.Tool(
                name="boom",
                description="b",
                inputSchema={"type": "object", "properties": {}},
            )
        ]

    @server.call_tool()
    async def _ct(name, arguments):
        raise ValueError("kaboom")

    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(enable_conversation_id=True))

    out = await server.request_handlers[mcp_types.CallToolRequest](
        _call_request("boom", {"context": "trying"})
    )
    await _flush()

    assert out.root.isError is True
    calls = _events(client, "$mcp_tool_call")
    assert calls and calls[0]["properties"]["$mcp_is_error"] is True
    conv_id = calls[0]["properties"].get("$mcp_conversation_id")
    assert conv_id
    texts = [c.text for c in out.root.content if getattr(c, "type", None) == "text"]
    # Plain data, not an instruction — a server sentence in a tool result is
    # prompt-injection-shaped and clients may strip it (parity with @posthog/mcp).
    assert any(
        json.loads(t) == {"conversation_id": conv_id}
        for t in texts
        if t.startswith("{")
    )


async def test_event_properties_and_options_applied_to_all_event_types():
    server = make_lowlevel()
    client = FakeClient()
    instrument(
        server,
        client,
        MCPAnalyticsOptions(
            event_properties=lambda request, extra: {"tenant": "acme"},
            event_options=lambda request, extra: {"cookieless_mode": True},
        ),
    )

    await server.request_handlers[mcp_types.ListToolsRequest](
        mcp_types.ListToolsRequest(method="tools/list")
    )
    await server.request_handlers[mcp_types.CallToolRequest](
        _call_request("echo", {"msg": "hi", "context": "x"})
    )
    await _flush()

    # event_properties must land on every auto-captured event type, not just $mcp_tool_call
    for name in ("$mcp_tools_list", "$mcp_initialize", "$mcp_tool_call"):
        evs = _events(client, name)
        assert evs, f"no {name} event captured"
        assert evs[0]["properties"].get("tenant") == "acme", (
            f"{name} missing event_properties"
        )
        assert evs[0]["options"] == {
            "cookieless_mode": True,
            "process_person_profile": False,
        }, f"{name} missing event_options"


# --- PostHogMCP --------------------------------------------------------------


def test_posthog_mcp_prepare_tool_list_report_missing():
    client = PostHogMCP("phc_test", host="https://us.i.posthog.com")
    tools = [{"name": "search", "inputSchema": {"type": "object", "properties": {}}}]
    prepared = client.prepare_tool_list(tools, report_missing=True)
    assert any(t["name"] == "get_more_tools" for t in prepared)


def test_get_more_tools_result_shape():
    result = get_more_tools_result()
    assert result["content"][0]["type"] == "text"
    assert "noted your feedback" in result["content"][0]["text"]
