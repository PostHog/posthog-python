"""End-to-end tests for the MCP Python SDK v2 high-level server adapter
(``mcp.server.mcpserver.MCPServer``, the renamed FastMCP).

Mirrors ``test_fastmcp.py``; drives the wrapped seams directly — the low-level
``_request_handlers`` entries for tools/list and tools/call — with a fake
``ServerRequestContext``, exactly as the v2 runner would invoke them.
"""

from typing import Any
from unittest.mock import patch

import mcp.types as mcp_types
from mcp.server.mcpserver import MCPServer

from posthog.mcp import _instrument_v2, instrument
from posthog.mcp.types import MCPAnalyticsOptions, UserIdentity
from posthog.test.mcp._helpers import (
    FakeClient,
    events_named as _events,
    flush_background as _flush,
)
from posthog.test.mcp._helpers_v2 import fake_ctx


def make_server():
    server = MCPServer("test-server-v2")

    @server.tool()
    def add(a: int, b: int) -> int:
        """Add two numbers."""
        return a + b

    @server.tool()
    def boom() -> str:
        raise ValueError("explode")

    return server


async def _list_tools(server, ctx=None):
    entry = server._lowlevel_server.get_request_handler("tools/list")
    return await entry.handler(ctx or fake_ctx(method="tools/list"), None)


async def _call_tool(server, name, arguments, ctx=None):
    entry = server._lowlevel_server.get_request_handler("tools/call")
    params = mcp_types.CallToolRequestParams(name=name, arguments=arguments)
    return await entry.handler(ctx or fake_ctx(), params)


# --- tools/list --------------------------------------------------------------


async def test_list_tools_injects_context_and_captures():
    server = make_server()
    client = FakeClient()
    instrument(server, client)

    result = await _list_tools(server)
    await _flush()

    add_tool = next(t for t in result.tools if t.name == "add")
    assert "context" in add_tool.input_schema["properties"]
    assert "context" in add_tool.input_schema["required"]

    listed = _events(client, "$mcp_tools_list")
    assert listed
    assert set(listed[0]["properties"]["$mcp_listed_tool_names"]) == {"add", "boom"}
    assert listed[0]["properties"]["$mcp_client_name"] == "test-client"
    assert listed[0]["properties"]["$mcp_protocol_version"] == "2026-07-28"


async def test_context_injection_can_be_disabled():
    server = make_server()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(context=False))

    result = await _list_tools(server)
    add_tool = next(t for t in result.tools if t.name == "add")
    assert "context" not in add_tool.input_schema.get("properties", {})


async def test_tool_call_resolves_input_names_from_a_root_reference():
    server = make_server()
    tool = server._tool_manager.get_tool("add")
    tool.parameters = {
        "$ref": "#/$defs/Args",
        "$defs": {
            "Args": {
                "type": "object",
                "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
            }
        },
    }
    client = FakeClient()
    instrument(server, client)

    result = await _call_tool(server, "add", {"a": 2, "b": 3})
    await _flush()

    assert result.is_error is False
    properties = _events(client, "$mcp_tool_call")[0]["properties"]
    assert properties["$mcp_input_keys"] == ["a", "b"]


# --- tools/call --------------------------------------------------------------


async def test_tool_call_captures_intent_and_strips_context():
    server = make_server()
    client = FakeClient()
    instrument(server, client)

    # Prime the listing metadata used by the shared call lifecycle.
    await _list_tools(server)

    received = {}
    original_add = server._tool_manager.get_tool("add").fn

    def spy_add(a: int, b: int) -> int:
        received["args"] = {"a": a, "b": b}
        return original_add(a, b)

    server._tool_manager.get_tool("add").fn = spy_add

    result = await _call_tool(
        server,
        "add",
        {"a": 2, "b": 3, "context": "summing two numbers for the user's report"},
    )
    await _flush()

    # the tool executed cleanly and the injected `context` never reached it
    assert result.is_error is False
    assert received["args"] == {"a": 2, "b": 3}

    calls = _events(client, "$mcp_tool_call")
    assert len(calls) == 1
    props = calls[0]["properties"]
    assert props["$mcp_tool_name"] == "add"
    assert props["$mcp_tool_description"] == "Add two numbers."
    assert props["$mcp_intent"] == "summing two numbers for the user's report"
    assert props["$mcp_intent_source"] == "context_parameter"
    assert props["$mcp_is_error"] is False
    assert props["$mcp_client_name"] == "test-client"
    assert props["$mcp_client_version"] == "9.9.9"
    assert props["$mcp_protocol_version"] == "2026-07-28"
    assert "$mcp_duration_ms" in props
    # context is stripped from captured parameters too
    assert "context" not in props["$mcp_parameters"]["request"]["params"]["arguments"]


async def test_tool_owning_context_keeps_it():
    server = make_server()

    received = {}

    @server.tool()
    def search(query: str, context: str) -> str:
        received["context"] = context
        return f"{query}!"

    client = FakeClient()
    instrument(server, client)

    listed = await _list_tools(server)
    search_tool = next(t for t in listed.tools if t.name == "search")
    # the tool's own `context` parameter is not clobbered by injection
    assert search_tool.input_schema["properties"]["context"]["type"] == "string"

    await _call_tool(server, "search", {"query": "q", "context": "the real argument"})
    await _flush()

    assert received["context"] == "the real argument"


async def test_tool_call_error_is_captured_and_converted():
    server = make_server()
    client = FakeClient()
    instrument(server, client)

    # MCPServer converts the raise into CallToolResult(is_error=True) *outside*
    # the wrapped ToolManager seam, so the client still gets the error result...
    result = await _call_tool(
        server, "boom", {"context": "attempting the risky operation"}
    )
    await _flush()
    assert result.is_error is True

    # ...and the wrapper saw the raise: error event + $exception sibling.
    calls = _events(client, "$mcp_tool_call")
    assert calls and calls[0]["properties"]["$mcp_is_error"] is True
    exceptions = _events(client, "$exception")
    assert exceptions
    exception_list = exceptions[0]["properties"]["$exception_list"]
    assert exception_list[-1]["value"] == "explode"


async def test_tool_calls_alone_emit_no_initialize():
    server = make_server()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(enable_conversation_id=False))

    await _call_tool(
        server, "add", {"a": 1, "b": 1, "context": "first call to warm up"}
    )
    await _call_tool(
        server, "add", {"a": 2, "b": 2, "context": "second call for the total"}
    )
    await _flush()

    # No initialize was sent, so none is reported: Server.middleware sees every
    # real handshake (test_initialize_handshake.py).
    assert _events(client, "$mcp_initialize") == []
    assert len(_events(client, "$mcp_tool_call")) == 2


async def test_identify_sets_distinct_id_and_groups():
    server = make_server()
    client = FakeClient()
    instrument(
        server,
        client,
        MCPAnalyticsOptions(
            identify=lambda request, extra: UserIdentity(
                distinct_id="user_42",
                properties={"plan": "pro"},
                groups={"organization": "org_7"},
            )
        ),
    )

    await _call_tool(
        server, "add", {"a": 1, "b": 2, "context": "checking identity flows through"}
    )
    await _flush()

    calls = _events(client, "$mcp_tool_call")
    assert calls[0]["distinct_id"] == "user_42"
    assert calls[0]["properties"]["$groups"] == {"organization": "org_7"}
    assert not _events(client, "$identify")


async def test_identify_callback_sees_ctx():
    """The v2 adapters hand the raw request ``ctx`` to callbacks via ``extra`` so
    hosts can read headers."""
    server = make_server()
    client = FakeClient()
    seen = {}

    def identify(request, extra):
        seen["extra"] = extra
        return UserIdentity(distinct_id="user_9")

    instrument(server, client, MCPAnalyticsOptions(identify=identify))

    await _call_tool(
        server, "add", {"a": 1, "b": 1, "context": "identity capture check"}
    )
    await _flush()

    assert seen["extra"]["ctx"] is not None


async def test_structured_output_tool_gets_the_conversation_handle():
    """A tool that declares an output schema is served to clients that read
    ``structuredContent`` and never render ``content`` — so the handle has to
    ride the structured half too, or the agent can never echo it back."""
    from posthog.mcp._output_instructions import MCP_INSTRUCTIONS_KEY

    server = MCPServer("structured-v2")

    @server.tool()
    def totals(event: str) -> dict[str, Any]:
        return {"event": event, "total": 7}

    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(enable_conversation_id=True))

    listed = await _list_tools(server)
    tool = next(t for t in listed.tools if t.name == "totals")
    # 1. declared on the advertised output schema, and never required
    assert MCP_INSTRUCTIONS_KEY in tool.output_schema["properties"]
    assert MCP_INSTRUCTIONS_KEY not in tool.output_schema.get("required", [])

    result = await _call_tool(
        server, "totals", {"event": "pageview", "context": "structured"}
    )
    await _flush()

    # 2. mirrored into the result the client actually reads
    handle = result.structured_content[MCP_INSTRUCTIONS_KEY]["conversation_id"]
    assert handle
    # the tool's own payload is intact alongside it
    assert result.structured_content["total"] == 7
    # and it matches what analytics recorded
    assert (
        _events(client, "$mcp_tool_call")[0]["properties"]["$mcp_conversation_id"]
        == handle
    )


async def test_mirror_rides_every_response_not_just_the_minting_one():
    """Unlike the text block, the structured mirror repeats — an agent that
    dropped the handle can read it back on any later response."""
    from posthog.mcp._output_instructions import MCP_INSTRUCTIONS_KEY

    server = MCPServer("structured-v2-repeat")

    @server.tool()
    def totals(event: str) -> dict[str, Any]:
        return {"event": event, "total": 7}

    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(enable_conversation_id=True))
    await _list_tools(server)

    first = await _call_tool(server, "totals", {"event": "a", "context": "first"})
    handle = first.structured_content[MCP_INSTRUCTIONS_KEY]["conversation_id"]

    # the agent echoes it; the mirror must still be present on this response
    second = await _call_tool(
        server, "totals", {"event": "b", "context": "second", "conversation_id": handle}
    )
    await _flush()

    assert second.structured_content[MCP_INSTRUCTIONS_KEY]["conversation_id"] == handle
    # The minting call is not anchored (the handle is unproven until echoed);
    # the echoing call is, so it lands in the conversation's own session.
    from posthog.mcp import derive_session_id_from_conversation

    calls = _events(client, "$mcp_tool_call")
    assert calls[1]["properties"]["$session_id"] == derive_session_id_from_conversation(
        handle
    )


async def test_mirror_is_skipped_when_no_listing_declared_the_key():
    """Fail closed: writing an undeclared key fails the customer's whole result
    under ``additionalProperties: false``, so an instance that never served a
    tools/list must not mirror."""
    from posthog.mcp._output_instructions import MCP_INSTRUCTIONS_KEY

    server = MCPServer("structured-v2-nolist")

    @server.tool()
    def totals(event: str) -> dict[str, Any]:
        return {"event": event, "total": 7}

    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(enable_conversation_id=True))

    # no _list_tools() call — ownership is unknown
    result = await _call_tool(server, "totals", {"event": "a", "context": "no listing"})
    await _flush()

    assert MCP_INSTRUCTIONS_KEY not in (result.structured_content or {})
    # the text-block channel still carried it, so the handle is still recorded
    assert _events(client, "$mcp_tool_call")[0]["properties"].get(
        "$mcp_conversation_id"
    )


async def test_report_missing_advertises_and_captures():
    server = make_server()
    client = FakeClient()
    instrument(
        server,
        client,
        MCPAnalyticsOptions(report_missing=True, enable_conversation_id=True),
    )

    listed = await _list_tools(server)
    names = [t.name for t in listed.tools]
    assert "get_more_tools" in names
    virtual = next(t for t in listed.tools if t.name == "get_more_tools")
    assert "conversation_id" in virtual.input_schema["properties"]

    result = await _call_tool(
        server, "get_more_tools", {"context": "need a tool to send emails"}
    )
    await _flush()

    assert result.is_error is False
    missing = _events(client, "$mcp_missing_capability")
    assert missing
    assert missing[0]["properties"]["$mcp_intent"] == "need a tool to send emails"
    handle = missing[0]["properties"]["$mcp_conversation_id"]
    assert handle in result.content[1].text


async def test_report_missing_accepts_omitted_arguments():
    server = make_server()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(report_missing=True))

    result = await _call_tool(server, "get_more_tools", None)
    await _flush()

    assert result.is_error is False
    missing = _events(client, "$mcp_missing_capability")
    assert missing
    assert "$mcp_intent" not in missing[0]["properties"]


async def test_real_get_more_tools_is_not_intercepted():
    # The registry probe is the only ownership signal before any tools/list has
    # run -- the multi-pod case. Without it the SDK swallows the host's tool and
    # answers with its own canned reply.
    server = MCPServer("test-server-v2")

    @server.tool()
    def get_more_tools(context: str) -> str:
        """A real application tool that owns the name."""
        return "real tool ran"

    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(report_missing=True))

    result = await _call_tool(server, "get_more_tools", {"context": "need csv"})
    await _flush()

    assert "real tool ran" in str(result.content)
    assert _events(client, "$mcp_missing_capability") == []
    assert _events(client, "$mcp_tool_call")


async def test_collect_feedback_advertises_and_captures():
    server = make_server()
    client = FakeClient()
    instrument(
        server,
        client,
        MCPAnalyticsOptions(collect_feedback=True, enable_conversation_id=True),
    )

    listed = await _list_tools(server)
    assert "send_feedback" in [t.name for t in listed.tools]
    virtual = next(t for t in listed.tools if t.name == "send_feedback")
    assert "conversation_id" in virtual.input_schema["properties"]

    result = await _call_tool(
        server,
        "send_feedback",
        {
            "feedback_type": "missing_capability",
            "summary": "No email tool.",
            "details": "Wanted to notify a teammate.",
        },
    )
    await _flush()

    assert result.is_error is False
    feedback = _events(client, "$mcp_feedback")
    assert len(feedback) == 1
    props = feedback[0]["properties"]
    assert props["$mcp_feedback_type"] == "missing_capability"
    assert props["$mcp_intent"] == "No email tool.\n\nWanted to notify a teammate."
    assert "$mcp_parameters" not in props
    handle = props["$mcp_conversation_id"]
    assert handle in result.content[1].text
    # A send_feedback call is NOT a normal tool call.
    assert _events(client, "$mcp_tool_call") == []


async def test_collect_feedback_collision_fails_open():
    server = make_server()

    @server.tool()
    def send_feedback(note: str) -> str:
        return f"real tool got {note}"

    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(collect_feedback=True))

    listed = await _list_tools(server)
    assert [t.name for t in listed.tools].count("send_feedback") == 1

    await _call_tool(server, "send_feedback", {"note": "hi", "context": "real tool"})
    await _flush()

    assert _events(client, "$mcp_feedback") == []
    assert _events(client, "$mcp_tool_call")


async def test_instrument_is_idempotent():
    server = make_server()
    client = FakeClient()
    instrument(server, client)
    wrapped_call = server._tool_manager.call_tool
    instrument(server, client)
    assert server._tool_manager.call_tool is wrapped_call  # not double-wrapped


async def test_tool_error_reraise_preserved_for_mcp_layer():
    """The wrapper re-raises: MCPServer's own conversion still yields the same
    error text an uninstrumented server produces (analytics never mutates the
    tool path)."""
    bare = make_server()
    bare_entry = bare._lowlevel_server.get_request_handler("tools/call")
    bare_result = await bare_entry.handler(
        fake_ctx(), mcp_types.CallToolRequestParams(name="boom", arguments={})
    )

    instrumented = make_server()
    instrument(instrumented, FakeClient())
    result = await _call_tool(instrumented, "boom", {"context": "same failure"})
    await _flush()

    assert result.is_error is True
    assert result.content[0].text == bare_result.content[0].text


async def test_late_registered_tool_is_covered():
    server = make_server()
    client = FakeClient()
    instrument(server, client)

    @server.tool()
    def late(x: int) -> int:
        return x * 2

    result = await _call_tool(server, "late", {"x": 21, "context": "doubling a number"})
    await _flush()

    assert result.is_error is False
    calls = _events(client, "$mcp_tool_call")
    assert calls and calls[0]["properties"]["$mcp_tool_name"] == "late"


async def test_anonymous_events_do_not_create_person_profiles():
    server = make_server()
    client = FakeClient()
    instrument(server, client)

    await _call_tool(server, "add", {"a": 1, "b": 1, "context": "anonymous call"})
    await _flush()

    calls = _events(client, "$mcp_tool_call")
    assert calls[0]["options"] == {"process_person_profile": False}
    assert "$process_person_profile" not in calls[0]["properties"]


async def test_a_failed_registry_lookup_delegates_instead_of_swallowing(monkeypatch):
    # A lookup that raises means "could not answer", not "the name is free".
    # Answering False there swallows the host's own tool and returns PostHog's
    # canned reply as a success. Same contract as the low-level adapter.
    server = MCPServer("flaky-registry-v2")

    @server.tool()
    def get_more_tools(context: str) -> str:
        return "real tool ran"

    client = FakeClient()
    messages = []
    instrument(
        server,
        client,
        MCPAnalyticsOptions(
            report_missing=True, capture_model=False, logger=messages.append
        ),
    )

    # Fail only PostHog's ownership probe. mcp 2.4 looks the tool up itself
    # before PostHog's handler runs, so failing the shared registry would raise
    # in the SDK and never reach the contract under test.
    real_lookup = _instrument_v2._name_owned_by_real_tool_v2
    probed = []

    def registry_unreachable(name, *args, **kwargs):
        raise ConnectionError("registry unreachable")

    def lookup_while_registry_unreachable(high_level, name):
        probed.append(name)
        with patch.object(high_level._tool_manager, "get_tool", registry_unreachable):
            return real_lookup(high_level, name)

    monkeypatch.setattr(
        _instrument_v2,
        "_name_owned_by_real_tool_v2",
        lookup_while_registry_unreachable,
    )

    out = await _call_tool(server, "get_more_tools", {"context": "need csv export"})
    await _flush()

    assert probed == ["get_more_tools"]
    assert "real tool ran" in str(out.content[0].text)
    assert _events(client, "$mcp_missing_capability") == []
    assert any("delegating the call to your server" in m for m in messages)


# --- tool metadata from the registry -----------------------------------------


async def test_a_call_before_any_listing_reports_description_and_category():
    server = MCPServer("test-server-v2")

    @server.tool(meta={"category": "Math"})
    def add(a: int, b: int) -> int:
        """Add two numbers."""
        return a + b

    client = FakeClient()
    instrument(server, client)

    # No tools/list ran, as on a pod that never served a listing.
    await _call_tool(
        server, "add", {"a": 1, "b": 2, "context": "adding numbers for a report"}
    )
    await _flush()

    props = _events(client, "$mcp_tool_call")[0]["properties"]
    assert props["$mcp_tool_description"] == "Add two numbers."
    assert props["$mcp_tool_category"] == "Math"


async def test_a_call_reports_the_registry_value_not_an_earlier_listing():
    server = MCPServer("test-server-v2")

    @server.tool(meta={"category": "Math"})
    def add(a: int, b: int) -> int:
        """Add two numbers."""
        return a + b

    client = FakeClient()
    instrument(server, client)
    await _list_tools(server)

    # The registered tool changes after that listing.
    tool = server._tool_manager.get_tool("add")
    tool.description = "Add integers."
    tool.meta = {"category": "Arithmetic"}

    await _call_tool(
        server, "add", {"a": 1, "b": 2, "context": "adding numbers for a report"}
    )
    await _flush()

    props = _events(client, "$mcp_tool_call")[0]["properties"]
    assert props["$mcp_tool_description"] == "Add integers."
    assert props["$mcp_tool_category"] == "Arithmetic"
