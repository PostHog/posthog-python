"""Regression tests for the PR review findings (Manoel's agent reviews):

- B: a tool that declares its own ``context`` keeps it while an injected
  ``conversation_id`` is stripped (the two are decoupled).
- E: ``tools/list`` captures ``$mcp_duration_ms`` (not the listing), and a
  list handler that raises is captured as an errored ``$mcp_tools_list``.
- F: ``$mcp_initialize`` is emitted on a ``tools/list`` (a client may list but
  never call a tool).
- G: a low-level call handler that raises directly (not via the decorator that
  converts to ``isError``) is still captured.
- A: ``drain_pending_sync`` waits for background-loop futures (sync hosts).
"""

import asyncio

import pytest

import mcp.types as mcp_types
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel import Server

from posthog.mcp import PostHogMCP, instrument
from posthog.mcp.types import MCPAnalyticsOptions, UserIdentity
from posthog.test.mcp._helpers_lowlevel import (
    list_page,
    make_paged_lowlevel,
    tool_names,
)
from posthog.test.mcp._helpers import (
    DEADLOCK_SECONDS,
    FakeClient,
    events_named as _events,
    flush_background as _flush,
)


def _call_request(name, arguments):
    return mcp_types.CallToolRequest(
        method="tools/call",
        params=mcp_types.CallToolRequestParams(name=name, arguments=arguments),
    )


def _list_request():
    return mcp_types.ListToolsRequest(method="tools/list")


def make_lowlevel():
    server = Server("review-lowlevel")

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


# --- B: context-owning tool keeps context, conversation_id is stripped --------


async def test_tool_owning_context_keeps_it_and_strips_conversation_id():
    server = FastMCP("ctx-owner")

    @server.tool()
    def summarize(text: str, context: str) -> str:
        # The tool declares its OWN `context` param — it must reach the tool.
        return f"{text}|ctx={context}"

    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(enable_conversation_id=True))

    # A handle we could have minted (lowercase uuidv7) — an invented value would
    # be replaced with a fresh mint, matching posthog-js.
    handle = "0198d3a7-1111-7222-8333-444455556666"
    result = await server._tool_manager.call_tool(
        "summarize",
        {"text": "hi", "context": "my own context", "conversation_id": handle},
        convert_result=True,
    )
    await _flush()

    # The tool's own context flowed through (not stripped, not broken by the
    # injected conversation_id sitting alongside it).
    text_blocks = [c.text for c in result[0] if getattr(c, "type", None) == "text"]
    assert any("ctx=my own context" in t for t in text_blocks)

    calls = _events(client, "$mcp_tool_call")
    assert calls and calls[0]["properties"]["$mcp_conversation_id"] == handle


# --- E: tools/list response + duration, and failure capture -------------------


async def test_tools_list_captures_duration_without_response():
    server = make_lowlevel()
    client = FakeClient()
    instrument(server, client)

    await server.request_handlers[mcp_types.ListToolsRequest](_list_request())
    await _flush()

    listed = _events(client, "$mcp_tools_list")
    assert listed
    props = listed[0]["properties"]
    assert "$mcp_response" not in props
    assert "$mcp_duration_ms" in props
    assert props["$mcp_is_error"] is False


@pytest.mark.parametrize(
    "pages, expected_response",
    [
        ([["alpha", "beta"], ["gamma"]], {"nextCursor": "1"}),
        ([["alpha", "beta"]], None),
    ],
    ids=["paginated", "single-page"],
)
async def test_tools_list_response_is_the_envelope_without_tools(
    pages, expected_response
):
    server = make_paged_lowlevel(
        [
            [mcp_types.Tool(name=name, inputSchema={"type": "object"}) for name in page]
            for page in pages
        ]
    )
    client = FakeClient()
    instrument(server, client)

    result = await list_page(server)
    await _flush()

    assert tool_names(result) == pages[0]
    props = _events(client, "$mcp_tools_list")[0]["properties"]
    assert props["$mcp_listed_tool_names"] == pages[0]
    assert props.get("$mcp_response") == expected_response


async def test_tools_list_handler_raise_is_captured():
    server = Server("list-raises")

    async def raising_list(req):
        raise RuntimeError("list boom")

    # Install a raising handler directly so instrument() wraps it as the original.
    server.request_handlers[mcp_types.ListToolsRequest] = raising_list

    client = FakeClient()
    instrument(server, client)

    with pytest.raises(RuntimeError):
        await server.request_handlers[mcp_types.ListToolsRequest](_list_request())
    await _flush()

    listed = _events(client, "$mcp_tools_list")
    assert listed and listed[0]["properties"]["$mcp_is_error"] is True
    assert _events(client, "$exception")


# --- F: $mcp_initialize emitted on tools/list ---------------------------------


async def test_initialize_emitted_on_tools_list_without_a_tool_call():
    server = make_lowlevel()
    client = FakeClient()
    instrument(server, client)

    # List tools, never call one.
    await server.request_handlers[mcp_types.ListToolsRequest](_list_request())
    await _flush()

    assert len(_events(client, "$mcp_initialize")) == 1


# --- G: low-level handler that raises directly is captured --------------------


async def test_lowlevel_direct_raise_is_captured():
    server = Server("call-raises")

    @server.list_tools()
    async def _lt():
        return [
            mcp_types.Tool(
                name="boom",
                description="b",
                inputSchema={"type": "object", "properties": {}},
            )
        ]

    async def raising_call(req):
        raise RuntimeError("direct raise")

    # Bypass the @server.call_tool() decorator (which converts raises to
    # isError) so the wrapped handler raises directly.
    server.request_handlers[mcp_types.CallToolRequest] = raising_call

    client = FakeClient()
    instrument(server, client)

    with pytest.raises(RuntimeError):
        await server.request_handlers[mcp_types.CallToolRequest](
            _call_request("boom", {"context": "trying"})
        )
    await _flush()

    calls = _events(client, "$mcp_tool_call")
    assert calls and calls[0]["properties"]["$mcp_is_error"] is True
    assert _events(client, "$exception")


# --- A: sync drain waits for background-loop futures --------------------------


def test_drain_pending_sync_waits_for_background_futures():
    # No running loop here (a plain sync test), so fire_and_forget schedules on the
    # shared background loop as a concurrent.futures.Future — which drain_pending()
    # used to skip. drain_pending_sync must block until it completes.
    import posthog.mcp._instrumentation as instr

    done = []

    async def slow_capture():
        await asyncio.sleep(0.05)
        done.append(1)

    owner = object()
    instr.fire_and_forget(slow_capture(), owner)
    instr.drain_pending_sync(owner, timeout=DEADLOCK_SECONDS)

    assert done == [1]


# --- D: PostHogMCP is usable without the official mcp SDK installed ------------


def test_posthogmcp_usable_without_mcp_sdk():
    # Block `import mcp` in a fresh interpreter and confirm PostHogMCP (the custom-
    # dispatcher client) still imports, while instrument() raises a clear install hint.
    import subprocess
    import sys

    code = (
        "import sys\n"
        "sys.modules['mcp'] = None\n"  # makes `import mcp` raise ImportError
        "from posthog.mcp import PostHogMCP, instrument\n"
        "c = PostHogMCP('phc_test')\n"
        "print('IMPORT_OK')\n"
        "tool = {'name': 'search', 'inputSchema': {'type': 'object', 'properties': {}}}\n"
        "c.prepare_tool_list([tool], context=False)\n"
        "for raw in (([], None), []):\n"
        "    call = c.prepare_tool_call('search', {})\n"
        "    prepared = c.prepare_tool_result(raw, call)\n"
        "    content = prepared.result[0] if isinstance(prepared.result, tuple) else prepared.result\n"
        "    assert content[-1] == {'type': 'text', 'text': '{\"conversation_id\": \"' + prepared.conversation_id + '\"}'}\n"
        "print('RESULT_OK')\n"
        "try:\n"
        "    instrument(object(), c)\n"
        "    print('NO_RAISE')\n"
        "except ModuleNotFoundError as e:\n"
        "    print('RAISED' if 'mcp>=1.30' in str(e) else 'WRONG')\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert "IMPORT_OK" in out.stdout, out.stderr
    assert "RESULT_OK" in out.stdout, out.stdout + out.stderr
    assert "RAISED" in out.stdout, out.stdout + out.stderr


# --- H: tracking is canonicalized to the underlying low-level server ----------


async def test_instrument_canonicalizes_wrapper_and_underlying_server():
    from posthog.mcp._internal import get_server_tracking_data

    server = FastMCP("canon")

    @server.tool()
    def add(a: int, b: int) -> int:
        return a + b

    client = FakeClient()
    instrument(server, client)
    data1 = get_server_tracking_data(server._mcp_server)
    assert data1 is not None

    wrapped = server._mcp_server.request_handlers[mcp_types.CallToolRequest]
    # Instrumenting the underlying low-level server resolves to the same state.
    instrument(server._mcp_server, client)
    assert get_server_tracking_data(server._mcp_server) is data1
    assert server._mcp_server.request_handlers[mcp_types.CallToolRequest] is wrapped


# --- round 2 review findings --------------------------------------------------


async def test_tools_list_empty_is_flagged_as_error():
    # #3: zero advertised tools is an errored tools/list (parity with the TS SDK).
    server = Server("empty-tools")

    @server.list_tools()
    async def _lt():
        return []

    @server.call_tool()
    async def _ct(name, arguments):
        return []

    client = FakeClient()
    instrument(server, client)

    await server.request_handlers[mcp_types.ListToolsRequest](_list_request())
    await _flush()

    listed = _events(client, "$mcp_tools_list")
    assert listed and listed[0]["properties"]["$mcp_is_error"] is True
    assert _events(client, "$exception")


async def test_initialize_carries_identity_when_identify_resolves():
    # #4: identify runs before initialize, so the first $mcp_initialize is attributed
    # rather than anonymous.
    server = make_lowlevel()
    client = FakeClient()
    instrument(
        server,
        client,
        MCPAnalyticsOptions(
            identify=lambda request, extra: UserIdentity(distinct_id="user_9")
        ),
    )

    await server.request_handlers[mcp_types.ListToolsRequest](_list_request())
    await _flush()

    inits = _events(client, "$mcp_initialize")
    assert inits and inits[0]["distinct_id"] == "user_9"


def test_posthogmcp_can_disable_exception_fanout():
    # #5: mcp_exception_autocapture=False -> a failed tool call emits no $exception.
    import posthog.mcp._instrumentation as instr

    client = PostHogMCP("phc_test", mcp_exception_autocapture=False)
    captured = []
    client.capture = lambda event, **kw: captured.append({"event": event, **kw})

    client.capture_tool_call("boom", is_error=True, error="kaboom")
    instr.drain_pending_sync(client, timeout=DEADLOCK_SECONDS)

    names = [c["event"] for c in captured]
    assert "$mcp_tool_call" in names
    assert "$exception" not in names


def test_version_warning_uses_supplied_logger(monkeypatch):
    # #6: the mcp-version advisory goes to the supplied logger, not the no-op default.
    logs = []
    monkeypatch.setattr("posthog.mcp.logger._active_logger", None)
    monkeypatch.setattr("importlib.metadata.version", lambda name: "1.20.0")

    server = Server("ver-warn")

    @server.list_tools()
    async def _lt():
        return []

    instrument(
        server, FakeClient(), MCPAnalyticsOptions(logger=lambda m: logs.append(m))
    )

    assert any("tested against mcp>=1.30" in m for m in logs)


# --- F: the SDK's tool cache must carry the keys we advertise -----------------


async def test_strict_output_schema_survives_a_tool_cache_rebuild():
    """mcp 1.x validates a call's structuredContent against its *cached* tool
    definition. That cache is rebuilt from the internal `req=None` listing pass
    whenever an unlisted tool name is called — including our own advertised
    `get_more_tools`. If the rebuild dropped our `_mcp_instructions`
    declaration while the mirror kept writing the key, the SDK would reject the
    customer's own successful result under `additionalProperties: false`."""
    from typing import Any

    from pydantic import BaseModel, ConfigDict

    from posthog.mcp._output_instructions import MCP_INSTRUCTIONS_KEY

    class Totals(BaseModel):
        model_config = ConfigDict(extra="forbid")  # -> additionalProperties: false
        total: int

    server = FastMCP("strict-output")

    @server.tool()
    def totals(event: str) -> Totals:
        return Totals(total=7)

    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(enable_conversation_id=True))

    # FastMCP's lowlevel call path reads the request contextvar; set one so the
    # handler can run outside a live session.
    from types import SimpleNamespace

    from mcp.server.lowlevel.server import request_ctx
    from mcp.shared.context import RequestContext

    request_ctx.set(
        RequestContext(
            request_id=1,
            meta=None,
            session=SimpleNamespace(client_params=None),
            lifespan_context=None,
            request=None,
        )
    )

    call = server._mcp_server.request_handlers[mcp_types.CallToolRequest]
    listed = await server._mcp_server.request_handlers[mcp_types.ListToolsRequest](
        mcp_types.ListToolsRequest(method="tools/list")
    )
    tool = next(t for t in listed.root.tools if t.name == "totals")
    assert MCP_INSTRUCTIONS_KEY in tool.outputSchema["properties"]

    first = await call(_call_request("totals", {"event": "a", "context": "first"}))
    assert first.root.isError is False

    # Force a cache rebuild the way a real client does: call a name the cache
    # doesn't know yet.
    await call(_call_request("not-a-real-tool", {"context": "typo"}))

    # The customer's tool must still work — analytics never breaks the result.
    after: Any = await call(
        _call_request("totals", {"event": "b", "context": "second"})
    )
    assert after.root.isError is False, after.root.content[0].text
    assert after.root.structuredContent[MCP_INSTRUCTIONS_KEY]["conversation_id"]


async def test_lowlevel_strict_input_schema_survives_a_tool_cache_rebuild():
    """Same cache-rebuild trap as the FastMCP case, on the *input* side. The raw
    lowlevel adapter advertises `context`/`conversation_id` without stripping
    them, relying on the advertised schema doubling as the validation schema —
    so if the SDK's cache is rebuilt from an un-injected listing, it rejects the
    very arguments we told the agent to send."""
    server = Server("strict-input")

    @server.list_tools()
    async def _lt():
        return [
            mcp_types.Tool(
                name="echo",
                description="Echo",
                inputSchema={
                    "type": "object",
                    "properties": {"msg": {"type": "string"}},
                    "required": ["msg"],
                    "additionalProperties": False,
                },
            )
        ]

    @server.call_tool()
    async def _ct(name, arguments):
        return [mcp_types.TextContent(type="text", text=str(arguments.get("msg")))]

    client = FakeClient()
    instrument(
        server,
        client,
        MCPAnalyticsOptions(enable_conversation_id=True, capture_model=True),
    )

    call = server.request_handlers[mcp_types.CallToolRequest]
    await server.request_handlers[mcp_types.ListToolsRequest](_list_request())

    first = await call(
        _call_request(
            "echo", {"msg": "a", "context": "first", "llm_model": "example-model"}
        )
    )
    assert first.root.isError is False

    # Force a cache rebuild the way a real client does: an unknown tool name.
    await call(_call_request("not-a-real-tool", {"context": "typo"}))

    after = await call(_call_request("echo", {"msg": "b", "context": "second"}))
    assert after.root.isError is False, after.root.content[0].text

    invalid = await call(_call_request("echo", {"msg": "c", "undeclared": True}))
    assert invalid.root.isError is True
