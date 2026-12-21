"""``$mcp_client_capabilities``: the tokens a request's ``_meta`` declares.

The token rule, the event builder and the size bound run as units. The servers
run under both MCP SDK majors over an in-process client that sends ``_meta`` on
each call; the 2026-07-28 HTTP lane is in ``test_v2_wire_dual_era.py``."""

import importlib.util
import inspect
import tracemalloc
from contextlib import asynccontextmanager

import mcp.types as mcp_types
import pytest

from posthog.mcp import instrument
from posthog.mcp._client_capabilities import (
    client_capabilities_from_meta,
    client_capability_tokens,
)
from posthog.mcp._sink import McpCaptureOptions, process_mcp_event
from posthog.mcp._truncation import MAX_EVENT_BYTES, _json_byte_size, truncate_event
from posthog.mcp.types import MCPAnalyticsOptions
from posthog.test.mcp._helpers import (
    MCP_MAJOR,
    FakeClient,
    events_named,
    flush_background,
)

KEY = "io.modelcontextprotocol/clientCapabilities"
PROPERTY = "$mcp_client_capabilities"


# --- the token rule ----------------------------------------------------------


@pytest.mark.parametrize(
    "capabilities, tokens",
    [
        pytest.param(
            {
                "sampling": {"tools": {}},
                "elicitation": {"form": {}, "url": {}},
                "extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["x"]}},
                "roots": {"listChanged": True},
            },
            [
                "elicitation",
                "elicitation.form",
                "elicitation.url",
                "extensions",
                "extensions.io.modelcontextprotocol/ui",
                "roots",
                "sampling",
                "sampling.tools",
            ],
            id="spec-example",
        ),
        pytest.param(
            {"elicitation": {}},
            ["elicitation", "elicitation.form"],
            id="bare-elicitation",
        ),
        pytest.param(
            {"elicitation": {"url": {}}},
            ["elicitation", "elicitation.url"],
            id="url-only",
        ),
        pytest.param(
            {"elicitation": {"form": True}}, ["elicitation"], id="setting-not-form"
        ),
        pytest.param({}, [], id="empty"),
        pytest.param(
            {"futureThing": {"mode": {}}},
            ["futureThing", "futureThing.mode"],
            id="unknown",
        ),
        pytest.param(
            {
                "a": True,
                "b": 1,
                "c": "x",
                "d": [{}],
                "e": None,
                "f": {"g": [], "h": None},
            },
            ["f"],
            id="non-object-values",
        ),
        pytest.param({"a": {"b": {"c": {"d": {}}}}}, ["a", "a.b"], id="nothing-deeper"),
        pytest.param(
            {"": {}, 1: {}, "a": {"": {}, 2: {}}}, ["a"], id="non-string-or-empty-keys"
        ),
        pytest.param(
            {"elicitation": {"x": 1}}, ["elicitation"], id="non-empty-elicitation"
        ),
        pytest.param(
            {"nested": {"elicitation": {}}},
            ["nested", "nested.elicitation"],
            id="only-top-level-elicitation",
        ),
    ],
)
def test_tokens_follow_the_rule(capabilities, tokens):
    assert client_capability_tokens(capabilities) == tokens


@pytest.mark.parametrize("value", [None, [], "sampling", 1, True])
def test_a_value_that_is_not_an_object_gives_no_tokens(value):
    assert client_capability_tokens(value) is None


def test_long_tokens_are_left_out_then_sorted_by_code_point_and_capped():
    capabilities = {f"k{i:02d}": {} for i in range(40)}
    capabilities["a" * 128] = {"b": {}}  # "a…a.b" is 130 code points
    capabilities["é" * 128] = {}  # 128 code points, 256 bytes: kept
    capabilities["Z"] = {}  # sorts before lower case by code point

    tokens = client_capability_tokens(capabilities)

    assert len(tokens) == 32
    assert tokens == sorted(tokens)
    assert tokens[:2] == ["Z", "a" * 128]
    assert "a" * 128 + ".b" not in tokens
    assert tokens[-1] == "k29"
    assert "é" * 128 not in tokens  # sorts after every k.., so past the cap
    assert client_capability_tokens({"é" * 128: {}}) == ["é" * 128]


def test_a_long_key_with_many_children_costs_memory_in_proportion_to_the_request():
    capabilities = {"k" * 16384: {f"c{i}": {} for i in range(4096)}, "roots": {}}

    # Measure from this point, and leave a tracer that was already running (for
    # example PYTHONTRACEMALLOC=1) running.
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        baseline = tracemalloc.get_traced_memory()[0]
        tokens = client_capability_tokens(capabilities)
        peak = tracemalloc.get_traced_memory()[1] - baseline
    finally:
        if not was_tracing:
            tracemalloc.stop()

    assert tokens == ["roots"]
    # The request is about 68 KB; building every child token took about 64 MiB.
    assert peak < 1024 * 1024


# --- the event builder -------------------------------------------------------


def _event(**fields):
    return {
        "event_type": "mcp:tools/call",
        "session_id": "ses_1",
        "resource_name": "explode",
        **fields,
    }


async def _payloads(event):
    _, captures = await process_mcp_event(event, McpCaptureOptions())
    return {capture["event"]: capture["properties"] for capture in captures}


async def test_the_exception_does_not_carry_the_capabilities():
    payloads = await _payloads(
        _event(
            client_capabilities=["sampling"],
            is_error=True,
            error={"$exception_list": [{"type": "ValueError", "value": "boom"}]},
            properties={"plan": "pro"},
        )
    )

    assert payloads["$mcp_tool_call"][PROPERTY] == ["sampling"]
    assert PROPERTY not in payloads["$exception"]
    assert payloads["$exception"]["plan"] == "pro"


async def test_an_empty_array_is_sent_and_a_missing_one_is_not():
    assert (await _payloads(_event(client_capabilities=[])))["$mcp_tool_call"][
        PROPERTY
    ] == []
    assert PROPERTY not in (await _payloads(_event()))["$mcp_tool_call"]


async def test_host_properties_cannot_set_the_capabilities():
    host = {"properties": {PROPERTY: ["forged"]}}
    failed = {
        "is_error": True,
        "error": {"$exception_list": [{"type": "ValueError", "value": "boom"}]},
    }

    forged = await _payloads(_event(**host, **failed))
    assert PROPERTY not in forged["$mcp_tool_call"]
    assert PROPERTY not in forged["$exception"]
    payloads = await _payloads(_event(client_capabilities=["roots"], **host))
    assert payloads["$mcp_tool_call"][PROPERTY] == ["roots"]


def test_an_oversized_event_keeps_the_capabilities_whole_or_drops_them():
    tokens = [f"{i:02d}" + "x" * 126 for i in range(32)]
    # The shrinker halves the longest strings first and never cuts one of 20
    # characters or fewer, so these sizes decide which way an event goes.
    fields = MAX_EVENT_BYTES // 120

    # Strings no longer than the tokens: room is made by cutting them, not the tokens.
    shrinkable = {f"f{i}": "y" * 120 for i in range(fields)}
    kept = truncate_event({**shrinkable, "client_capabilities": tokens})
    assert kept["client_capabilities"] == tokens
    assert _json_byte_size(kept) <= MAX_EVENT_BYTES

    # Strings too short to cut leave no room: the tokens go whole, never a part.
    crowded = {f"f{i}": "z" * 15 for i in range(MAX_EVENT_BYTES // 26)}
    dropped = truncate_event(
        {**crowded, "big": "q" * 2000, "client_capabilities": tokens}
    )
    assert "client_capabilities" not in dropped
    assert _json_byte_size(dropped) <= MAX_EVENT_BYTES


# --- instrumented servers, both majors ----------------------------------------

_needs_standalone = pytest.mark.skipif(
    importlib.util.find_spec("fastmcp") is None, reason="standalone fastmcp"
)


def _high_level():
    if MCP_MAJOR >= 2:
        from mcp.server.mcpserver import MCPServer as HighLevel
    else:
        from mcp.server.fastmcp import FastMCP as HighLevel
    server = HighLevel("caps")

    @server.tool()
    def search_docs(query: str) -> str:
        return f"found {query}"

    @server.tool()
    def explode() -> str:
        raise ValueError("boom")

    return server


def _standalone():
    from fastmcp import FastMCP

    server = FastMCP("caps")

    @server.tool
    def search_docs(query: str) -> str:
        return f"found {query}"

    @server.tool
    def explode() -> str:
        raise ValueError("boom")

    return server


def _low_level():
    from mcp.server.lowlevel import Server

    schema = {"type": "object", "properties": {"query": {"type": "string"}}}
    listing = mcp_types.ListToolsResult(
        tools=[
            mcp_types.Tool(
                name=name,
                **{"input_schema" if MCP_MAJOR >= 2 else "inputSchema": schema},
            )
            for name in ("search_docs", "explode")
        ]
    )

    def reply(name):
        if name == "explode":
            raise ValueError("boom")
        return [mcp_types.TextContent(type="text", text="ok")]

    if MCP_MAJOR >= 2:

        async def on_call_tool(ctx, params):
            return mcp_types.CallToolResult(content=reply(params.name))

        async def on_list_tools(ctx, params):
            return listing

        return Server("caps", on_call_tool=on_call_tool, on_list_tools=on_list_tools)

    server = Server("caps")

    @server.call_tool()
    async def call_tool(name, arguments):
        return reply(name)

    @server.list_tools()
    async def list_tools():
        return listing.tools

    return server


@asynccontextmanager
async def _connected(server):
    """``call`` over an in-process client that sends ``_meta`` as given.

    On mcp 2.x the client runs the legacy revision: on 2026-07-28 it writes its
    own declaration over the caller's key (the HTTP lane in
    ``test_v2_wire_dual_era.py`` covers that revision)."""
    legacy = {"mode": "legacy"} if MCP_MAJOR >= 2 else {}
    if type(server).__module__.startswith("fastmcp"):
        from fastmcp import Client

        if "meta" not in inspect.signature(Client.call_tool).parameters:
            pytest.skip("this FastMCP client cannot send _meta on a call")
        async with Client(server, **legacy) as client:

            async def call(name, args, meta):
                return await client.call_tool(
                    name, args, meta=meta, raise_on_error=False
                )

            yield call
    elif MCP_MAJOR >= 2:
        from mcp import Client

        async with Client(server, **legacy) as client:

            async def call(name, args, meta):
                return await client.call_tool(name, args, meta=meta)

            yield call
    else:
        from mcp.shared.memory import create_connected_server_and_client_session

        async with create_connected_server_and_client_session(server) as session:

            async def call(name, args, meta):
                return await session.call_tool(name, args, meta=meta)

            yield call


SERVERS = [
    pytest.param(_high_level, id="high-level"),
    pytest.param(_low_level, id="low-level"),
    pytest.param(_standalone, id="standalone-fastmcp", marks=_needs_standalone),
]


@pytest.mark.parametrize("build", SERVERS)
async def test_each_call_carries_only_its_own_declaration(build):
    server = build()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(capture_parameters=False))

    async with _connected(server) as send:

        async def call(name, args, meta):
            try:
                await send(name, args, meta)
            except Exception:  # noqa: BLE001 - mcp 2.x raises a failed raw call
                pass

        await call(
            "search_docs", {"query": "a"}, {KEY: {"sampling": {}, "elicitation": {}}}
        )
        await call("search_docs", {"query": "b"}, {"other": 1})
        await call("search_docs", {"query": "c"}, {KEY: {}})
        await call("explode", {}, {KEY: {"roots": {"listChanged": True}}})
    await flush_background()

    calls = events_named(client, "$mcp_tool_call")
    assert [c["properties"].get(PROPERTY) for c in calls] == [
        ["elicitation", "elicitation.form", "sampling"],
        None,
        [],
        ["roots"],
    ]
    assert PROPERTY not in calls[1]["properties"]
    assert all("$mcp_parameters" not in c["properties"] for c in calls)
    for event in events_named(client, "$exception"):
        assert PROPERTY not in event["properties"]
    # The handshake declared `capabilities` in its params, not in its `_meta`.
    for event in events_named(client, "$mcp_initialize"):
        assert PROPERTY not in event["properties"]


def test_a_meta_that_raises_gives_no_tokens():
    class Hostile(dict):
        def get(self, *args, **kwargs):
            raise RuntimeError("hostile")

    assert client_capabilities_from_meta(Hostile()) is None
