"""A minted conversation handle folded into a tool's lone JSON-object result.

Some clients, such as Gemini, read only one text block of a result, so a
separate handle block would hide the tool's output on the first call of a
conversation. Expected texts are written out by hand, never derived from the
fold itself. The servers run under both MCP SDK majors over in-process clients.
"""

import importlib.util
import json
from contextlib import asynccontextmanager

import mcp.types as mcp_types
import pytest

import posthog.mcp._conversation_id as conversation_id_module
from posthog.mcp import PostHogMCP, instrument
from posthog.mcp.types import CollectFeedbackOptions, MCPAnalyticsOptions
from posthog.test.mcp._helpers import (
    MCP_MAJOR,
    FakeClient,
    events_named,
    flush_background,
)

HANDLE = "0198d3a7-1111-7222-8333-444455556666"
ENTRY = '"conversation_id":"0198d3a7-1111-7222-8333-444455556666"'
APPENDED = {"type": "text", "text": json.dumps({"conversation_id": HANDLE})}


@pytest.fixture(autouse=True)
def minted_handle(monkeypatch):
    """Every handle the SDK mints in this module is ``HANDLE``."""
    monkeypatch.setattr(conversation_id_module, "_uuid7", lambda: HANDLE)


def _prepare(tool_result):
    """A custom dispatcher's first call: a handle is minted for it, then the
    tool's result is prepared for the client."""
    posthog = PostHogMCP("phc_test", host="https://us.i.posthog.com")
    tool = {"name": "search_docs", "inputSchema": {"type": "object"}}
    posthog.prepare_tool_list([tool])
    call = posthog.prepare_tool_call("search_docs", {}, original_tool=tool)
    return posthog.prepare_tool_result(tool_result, call)


def _text_result(text):
    return {"content": [{"type": "text", "text": text}]}


# --- the fold rule -------------------------------------------------------------


@pytest.mark.parametrize(
    "text, folded",
    [
        pytest.param("{}", "{" + ENTRY + "}", id="empty object"),
        pytest.param('{"a":1}', '{"a":1,' + ENTRY + "}", id="one key"),
        pytest.param("{ }", "{" + ENTRY + " }", id="empty object with space"),
        pytest.param(
            '{\n  "title": "Flags",\n  "rank": 2\n}\n',
            '{\n  "title": "Flags",\n  "rank": 2,' + ENTRY + "\n}\n",
            id="formatting kept",
        ),
        pytest.param(
            '{"id":12345678901234567890,"ratio":1.10}',
            '{"id":12345678901234567890,"ratio":1.10,' + ENTRY + "}",
            id="numbers kept as written",
        ),
        pytest.param(
            '{"z":1,"a":2}', '{"z":1,"a":2,' + ENTRY + "}", id="key order kept"
        ),
        pytest.param(
            '{"note":"}"}', '{"note":"}",' + ENTRY + "}", id="brace inside a string"
        ),
        pytest.param(
            '{"meta":{"conversation_id":"theirs"}}',
            '{"meta":{"conversation_id":"theirs"},' + ENTRY + "}",
            id="nested conversation_id is the tool's data",
        ),
        pytest.param(
            ' \t{"a":[1,2]}\r\n', ' \t{"a":[1,2],' + ENTRY + "}\r\n", id="padding"
        ),
    ],
)
def test_a_json_object_gets_the_handle_spliced_in(text, folded):
    prepared = _prepare(_text_result(text))

    assert prepared.result == _text_result(folded)
    assert prepared.conversation_id == HANDLE


@pytest.mark.parametrize(
    "text",
    [
        pytest.param('{"conversation_id":"theirs"}', id="owns conversation_id"),
        pytest.param("[]", id="array"),
        pytest.param('[{"a":1}]', id="array of objects"),
        pytest.param('"{}"', id="JSON string holding an object"),
        pytest.param("42", id="number"),
        pytest.param("null", id="null"),
        pytest.param("found 3 docs", id="plain text"),
        pytest.param("", id="empty text"),
        pytest.param('{"a":1', id="invalid JSON"),
        pytest.param('{"a":1} {"b":2}', id="two values"),
        pytest.param('{"a":NaN}', id="NaN"),
        pytest.param('{"a":-Infinity}', id="Infinity"),
        pytest.param("\ufeff{}", id="byte order mark"),
        pytest.param("\u00a0{}", id="non-JSON whitespace"),
        pytest.param("[" * 100_000 + "]" * 100_000, id="nested too deep"),
    ],
)
def test_anything_else_gets_the_handle_in_its_own_block(text):
    prepared = _prepare(_text_result(text))

    assert prepared.result == {"content": [{"type": "text", "text": text}, APPENDED]}
    assert prepared.conversation_id == HANDLE


@pytest.mark.parametrize(
    "content, delivered",
    [
        pytest.param(
            [{"type": "text", "text": '{"a":1}'}],
            [{"type": "text", "text": '{"a":1,' + ENTRY + "}"}],
            id="one JSON-object block folds",
        ),
        pytest.param(
            [{"type": "text", "text": '{"a":1}', "annotations": {"priority": 1}}],
            [
                {
                    "type": "text",
                    "text": '{"a":1,' + ENTRY + "}",
                    "annotations": {"priority": 1},
                }
            ],
            id="the block keeps its other fields",
        ),
        pytest.param(
            [{"type": "text", "text": "{}"}, {"type": "text", "text": "{}"}],
            [{"type": "text", "text": "{}"}, {"type": "text", "text": "{}"}, APPENDED],
            id="two blocks append",
        ),
        pytest.param(
            [{"type": "text", "text": '{"conversation_id":"theirs"}'}],
            [{"type": "text", "text": '{"conversation_id":"theirs"}'}, APPENDED],
            id="owned key appends",
        ),
        pytest.param(
            [{"type": "image", "data": "e30=", "mimeType": "image/png"}],
            [{"type": "image", "data": "e30=", "mimeType": "image/png"}, APPENDED],
            id="non-text block appends",
        ),
        pytest.param([], [APPENDED], id="empty content appends"),
    ],
)
def test_a_dict_result_gets_the_handle_folded_or_appended(content, delivered):
    original = json.loads(json.dumps(content))
    result = {"content": content, "isError": False}

    prepared = _prepare(result)

    assert prepared.result == {"content": delivered, "isError": False}
    assert prepared.conversation_id == HANDLE
    assert result == {"content": original, "isError": False}


def test_sdk_models_fold_without_changing_the_original():
    block = mcp_types.TextContent(type="text", text='{"a":1}')
    tool_result = mcp_types.CallToolResult(content=[block])

    prepared = _prepare(tool_result)

    assert prepared.conversation_id == HANDLE
    assert prepared.result.content == [
        mcp_types.TextContent(type="text", text='{"a":1,' + ENTRY + "}")
    ]
    assert tool_result.content == [block] and block.text == '{"a":1}'


def test_a_result_without_content_is_not_delivered():
    result = {"content": "not a list"}

    prepared = _prepare(result)

    assert prepared.result is result
    assert prepared.conversation_id is None


# --- instrumented servers, both majors -------------------------------------------

TOOL_JSON = '{"results": [{"title": "Feature flags", "id": 12345678901234567890}]}'
FOLDED_JSON = (
    '{"results": [{"title": "Feature flags", "id": 12345678901234567890}],'
    '"conversation_id":"0198d3a7-1111-7222-8333-444455556666"}'
)
OWNED_JSON = '{"conversation_id": "the tool\'s own", "hits": 2}'
REPLIES = {"search_docs": TOOL_JSON, "own_id": OWNED_JSON}

_needs_standalone = pytest.mark.skipif(
    importlib.util.find_spec("fastmcp") is None, reason="standalone fastmcp"
)


def _high_level():
    if MCP_MAJOR >= 2:
        from mcp.server.mcpserver import MCPServer as HighLevel
    else:
        from mcp.server.fastmcp import FastMCP as HighLevel
    server = HighLevel("fold")

    @server.tool()
    def search_docs(query: str) -> str:
        return TOOL_JSON

    @server.tool()
    def own_id(query: str) -> str:
        return OWNED_JSON

    return server


def _standalone():
    from fastmcp import FastMCP

    server = FastMCP("fold")

    @server.tool
    def search_docs(query: str) -> str:
        return TOOL_JSON

    @server.tool
    def own_id(query: str) -> str:
        return OWNED_JSON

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
            for name in REPLIES
        ]
    )

    def reply(name):
        return [mcp_types.TextContent(type="text", text=REPLIES[name])]

    if MCP_MAJOR >= 2:

        async def on_call_tool(ctx, params):
            return mcp_types.CallToolResult(content=reply(params.name))

        async def on_list_tools(ctx, params):
            return listing

        return Server("fold", on_call_tool=on_call_tool, on_list_tools=on_list_tools)

    server = Server("fold")

    @server.call_tool()
    async def call_tool(name, arguments):
        return reply(name)

    @server.list_tools()
    async def list_tools():
        return listing.tools

    return server


@asynccontextmanager
async def _connected(server):
    """``call(name, args)`` over an in-process client, which carries no
    transport session, so the SDK mints a handle for a call without one."""
    legacy = {"mode": "legacy"} if MCP_MAJOR >= 2 else {}
    if type(server).__module__.startswith("fastmcp"):
        from fastmcp import Client

        async with Client(server, **legacy) as client:

            async def call(name, args):
                return await client.call_tool(name, args, raise_on_error=False)

            yield call
    elif MCP_MAJOR >= 2:
        from mcp import Client

        async with Client(server, **legacy) as client:

            async def call(name, args):
                return await client.call_tool(name, args)

            yield call
    else:
        from mcp.shared.memory import create_connected_server_and_client_session

        low_level = getattr(server, "_mcp_server", server)
        async with create_connected_server_and_client_session(low_level) as session:

            async def call(name, args):
                return await session.call_tool(name, args)

            yield call


SERVERS = [
    pytest.param(_high_level, id="high-level"),
    pytest.param(_low_level, id="low-level"),
    pytest.param(_standalone, id="standalone-fastmcp", marks=_needs_standalone),
]


def _texts(content):
    return [block.text for block in content]


def _recorded(event):
    """The first text block ``$mcp_response`` recorded, wherever the adapter's
    result shape put it, and whether the handle appears anywhere in it."""
    response = event["properties"]["$mcp_response"]
    pending = [response["content"]]
    while pending:
        value = pending.pop(0)
        if isinstance(value, dict) and value.get("type") == "text":
            return value["text"], HANDLE in json.dumps(response)
        if isinstance(value, list):
            pending[:0] = value
    return None, HANDLE in json.dumps(response)


@pytest.mark.parametrize("build", SERVERS)
async def test_a_json_object_result_carries_the_handle_in_its_own_block(build):
    server = build()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(enable_exception_autocapture=False))

    async with _connected(server) as call:
        first = await call("search_docs", {"query": "feature flags"})
        handle = json.loads(first.content[0].text)["conversation_id"]
        second = await call(
            "search_docs", {"query": "Feature flags", "conversation_id": handle}
        )
    await flush_background()

    assert _texts(first.content) == [FOLDED_JSON]
    assert _texts(second.content) == [TOOL_JSON]
    calls = [c["properties"] for c in events_named(client, "$mcp_tool_call")]
    assert [c["$mcp_conversation_id"] for c in calls] == [HANDLE, HANDLE]
    assert calls[0]["$session_id"] == calls[1]["$session_id"]
    assert [_recorded(c) for c in events_named(client, "$mcp_tool_call")] == [
        (TOOL_JSON, False),
        (TOOL_JSON, False),
    ]


async def test_a_high_level_tool_with_empty_content_gets_a_handle_model():
    """Callers of the server's own ``call_tool`` read ``.text`` off each block."""
    server = _high_level()

    @server.tool()
    def nothing_found(query: str) -> list:
        return []

    instrument(server, FakeClient())
    result = await server.call_tool("nothing_found", {"query": "x"})

    content = result if isinstance(result, list) else result.content
    assert [block.text for block in content] == [APPENDED["text"]]


@pytest.mark.parametrize("build", SERVERS)
async def test_an_object_with_its_own_conversation_id_keeps_it_and_gets_a_block(build):
    server = build()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(enable_exception_autocapture=False))

    async with _connected(server) as call:
        first = await call("own_id", {"query": "x"})
    await flush_background()

    assert _texts(first.content) == [OWNED_JSON, APPENDED["text"]]
    (event,) = events_named(client, "$mcp_tool_call")
    assert event["properties"]["$mcp_conversation_id"] == HANDLE
    assert _recorded(event) == (OWNED_JSON, False)


@pytest.mark.parametrize("build", SERVERS)
async def test_a_virtual_tool_reply_that_is_a_json_object_gets_the_handle_folded(
    build,
):
    server = build()
    client = FakeClient()
    options = CollectFeedbackOptions(on_feedback=lambda report: '{"filed": true}')
    instrument(server, client, MCPAnalyticsOptions(collect_feedback=options))

    async with _connected(server) as call:
        reply = await call(
            "send_feedback", {"feedback_type": "bug", "summary": "search is slow"}
        )
    await flush_background()

    assert _texts(reply.content) == ['{"filed": true,' + ENTRY + "}"]
    (event,) = events_named(client, "$mcp_feedback")
    assert event["properties"]["$mcp_conversation_id"] == HANDLE


# --- a custom dispatcher ---------------------------------------------------------


async def test_a_custom_dispatcher_folds_the_handle_and_keeps_one_session():
    posthog = PostHogMCP("phc_test", host="https://us.i.posthog.com")
    captured = []
    posthog.capture = lambda event, **kwargs: captured.append(
        {"event": event, **kwargs}
    )
    tool = {
        "name": "search_docs",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
    }
    posthog.prepare_tool_list([tool])

    def dispatch(args):
        call = posthog.prepare_tool_call("search_docs", args, original_tool=tool)
        tool_result = {"content": [{"type": "text", "text": TOOL_JSON}]}
        prepared = posthog.prepare_tool_result(tool_result, call)
        posthog.capture_tool_call(
            "search_docs",
            response=tool_result,
            session_id=prepared.session_id,
            conversation_id=prepared.conversation_id,
        )
        return prepared.result

    first = dispatch({"query": "feature flags"})
    second = dispatch({"query": "Feature flags", "conversation_id": HANDLE})
    await flush_background()

    assert first["content"] == [{"type": "text", "text": FOLDED_JSON}]
    assert second["content"] == [{"type": "text", "text": TOOL_JSON}]
    calls = [c["properties"] for c in events_named(captured, "$mcp_tool_call")]
    assert [c["$mcp_conversation_id"] for c in calls] == [HANDLE, HANDLE]
    assert calls[0]["$session_id"] == calls[1]["$session_id"]
