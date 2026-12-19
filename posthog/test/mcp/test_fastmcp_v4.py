"""Standalone FastMCP on the MCP SDK v2 registry, exercised through HTTP."""

from contextlib import asynccontextmanager

import httpx
import mcp.types as mcp_types
import pytest

pytest.importorskip("fastmcp", minversion="4")

from fastmcp import Context, FastMCP  # noqa: E402
from fastmcp.server.dependencies import get_http_headers  # noqa: E402
from fastmcp.server.middleware import Middleware  # noqa: E402
from fastmcp.server.middleware.tool_injection import ToolInjectionMiddleware  # noqa: E402
from fastmcp.server.providers import Provider  # noqa: E402
from fastmcp.tools import Tool  # noqa: E402

from posthog.mcp import MCPAnalyticsOptions, instrument  # noqa: E402
from posthog.test.mcp._helpers import (  # noqa: E402
    FakeClient,
    events_named,
    flush_background,
)
from posthog.test.mcp._helpers_v2 import (  # noqa: E402
    LEGACY_PROTOCOL_VERSION,
    MODERN_PROTOCOL_VERSION,
    legacy_headers,
    modern_headers,
    modern_meta,
)


@asynccontextmanager
async def wire(server):
    app = server.http_app(json_response=True, stateless_http=True)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as http:
            yield http


async def rpc(http, protocol, method, params):
    params = dict(params)
    headers = legacy_headers()
    if protocol == MODERN_PROTOCOL_VERSION:
        params["_meta"] = {**modern_meta(), **params.get("_meta", {})}
        headers = modern_headers(method, params.get("name"))
    else:
        headers["mcp-protocol-version"] = protocol
    response = await http.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert "error" not in body, body
    return body["result"]


async def initialize(http, protocol):
    if protocol == LEGACY_PROTOCOL_VERSION:
        await rpc(
            http,
            protocol,
            "initialize",
            {
                "protocolVersion": protocol,
                "capabilities": {},
                "clientInfo": {"name": "example-client", "version": "1.0"},
            },
        )


@pytest.mark.parametrize("protocol", [LEGACY_PROTOCOL_VERSION, MODERN_PROTOCOL_VERSION])
@pytest.mark.parametrize(
    "source", ["direct", "mounted", "provider", "middleware", "versioned"]
)
async def test_disabled_parameter_injection_does_not_list_tools(protocol, source):
    methods = []
    received = []

    class Requests(Middleware):
        async def on_request(self, context, call_next):
            methods.append(context.method)
            return await call_next(context)

    def echo(text: str, context: str, conversation_id: str, llm_model: str) -> str:
        """Echo text."""
        received.append((text, context, conversation_id, llm_model))
        return text

    tool = Tool.from_function(echo)
    server = FastMCP("no-catalog-walk", middleware=[Requests()])
    if source == "versioned":
        server.add_tool(Tool.from_function(echo, version="1"))

        @server.tool(name="echo", version="2")
        def newer(text: str) -> str:
            return text

    elif source == "mounted":
        child = FastMCP("child")
        child.add_tool(tool)
        server.mount(child, namespace="child")
    elif source == "provider":

        class Tools(Provider):
            async def _get_tool(self, name, version=None):
                return tool if name == "echo" else None

            async def _list_tools(self):
                return [tool]

        server.add_provider(Tools())
    elif source == "middleware":
        server.add_middleware(ToolInjectionMiddleware(tools=[tool]))
    else:
        server.add_tool(tool)
    sink = FakeClient()
    instrument(
        server,
        sink,
        MCPAnalyticsOptions(
            context=False,
            enable_conversation_id=False,
            capture_model=False,
        ),
    )
    arguments = {
        "text": "hi",
        "context": "application-context",
        "conversation_id": "application-id",
        "llm_model": "application-model",
    }
    async with wire(server) as http:
        await initialize(http, protocol)
        methods.clear()
        for _ in range(2):
            result = await rpc(
                http,
                protocol,
                "tools/call",
                {
                    "name": "child_echo" if source == "mounted" else "echo",
                    "arguments": arguments,
                    **(
                        {"_meta": {"fastmcp": {"version": "1"}}}
                        if source == "versioned"
                        else {}
                    ),
                },
            )
            assert not result.get("isError", False), result
            assert result["content"][0]["text"] == "hi"
        await flush_background()
    expected = ["tools/call"]
    # FastMCP <4.2 has no schema hook, so the MCP SDK lists tools to validate headers.
    if (
        protocol == MODERN_PROTOCOL_VERSION
        and server._mcp_server.get_tool_input_schema is None
    ):
        expected = ["tools/list", "tools/call"]
    assert methods == expected * 2
    assert (
        received
        == [("hi", "application-context", "application-id", "application-model")] * 2
    )
    calls = events_named(sink, "$mcp_tool_call")
    assert len(calls) == 2
    assert all(
        call["properties"]["$mcp_input_keys"] == sorted(arguments) for call in calls
    )
    assert all(
        call["properties"]["$mcp_tool_description"] == "Echo text." for call in calls
    )


@pytest.mark.parametrize("protocol", [LEGACY_PROTOCOL_VERSION, MODERN_PROTOCOL_VERSION])
@pytest.mark.parametrize("order", ["wrapper_first", "lowlevel_first", "wrapper_twice"])
async def test_capture_success_failure_and_sink_outage(protocol, order):
    server = FastMCP("example-server")
    sink = FakeClient()
    options = MCPAnalyticsOptions(enable_conversation_id=True, capture_model=True)
    targets = {
        "wrapper_first": [server, server._mcp_server],
        "lowlevel_first": [server._mcp_server, server],
        "wrapper_twice": [server, server],
    }
    for target in targets[order]:
        instrument(target, sink, options)
    received = []

    @server.tool()
    def add(a: int, b: int) -> str:
        received.append({"a": a, "b": b})
        return str(a + b)

    @server.tool()
    def fail() -> str:
        raise ValueError("example failure")

    async with wire(server) as http:
        await initialize(http, protocol)
        listed = await rpc(http, protocol, "tools/list", {})
        schema = next(t for t in listed["tools"] if t["name"] == "add")["inputSchema"]
        assert {"context", "conversation_id", "llm_model"} <= schema[
            "properties"
        ].keys()
        assert not {"context", "conversation_id", "llm_model"} & set(
            schema.get("required", [])
        )
        args = {"context": "example addition", "llm_model": "example-model"}
        result = await rpc(
            http,
            protocol,
            "tools/call",
            {"name": "add", "arguments": {"a": 2, "b": 3, **args}},
        )
        assert not result.get("isError", False)
        assert result["content"][0]["text"] == "5"
        assert received == [{"a": 2, "b": 3}]
        assert len(result["content"]) == 2
        failed = await rpc(
            http, protocol, "tools/call", {"name": "fail", "arguments": args}
        )
        assert failed["isError"]
        await flush_background()
        calls = events_named(sink, "$mcp_tool_call")
        assert len(calls) == 2
        assert [c["properties"]["$mcp_is_error"] for c in calls] == [False, True]
        assert all(c["properties"]["$mcp_protocol_version"] == protocol for c in calls)
        assert calls[0]["properties"]["$mcp_intent"] == "example addition"
        assert calls[0]["properties"]["$mcp_llm_model"] == "example-model"

        def unavailable(*args, **kwargs):
            raise RuntimeError("example capture outage")

        sink.capture = unavailable
        offline = await rpc(
            http, protocol, "tools/call", {"name": "add", "arguments": {"a": 3, "b": 4}}
        )
        assert not offline.get("isError", False)
        assert offline["content"][0]["text"] == "7"
        await flush_background()


@pytest.mark.parametrize("list_first", [False, True])
@pytest.mark.parametrize("source", ["direct", "mounted", "middleware"])
async def test_preserve_application_parameters(list_first, source):
    child = FastMCP("example-tools")

    def echo(context: str, conversation_id: str, llm_model: str) -> str:
        return f"{context}|{conversation_id}|{llm_model}"

    tool = Tool.from_function(echo)
    if source == "middleware":
        child.add_middleware(ToolInjectionMiddleware(tools=[tool]))
    else:
        child.add_tool(tool)
    server = FastMCP("example-app") if source == "mounted" else child
    if source == "mounted":
        server.mount(child, namespace="shared")
    name = "shared_echo" if source == "mounted" else "echo"
    sink = FakeClient()
    instrument(
        server,
        sink,
        MCPAnalyticsOptions(enable_conversation_id=True, capture_model=True),
    )
    async with wire(server) as http:
        if list_first:
            await rpc(http, MODERN_PROTOCOL_VERSION, "tools/list", {})
        result = await rpc(
            http,
            MODERN_PROTOCOL_VERSION,
            "tools/call",
            {
                "name": name,
                "arguments": {
                    "context": "own-context",
                    "conversation_id": "own-id",
                    "llm_model": "own-model",
                },
            },
        )
        assert not result.get("isError", False)
        assert result["content"][0]["text"] == "own-context|own-id|own-model"
        await flush_background()
    calls = events_named(sink, "$mcp_tool_call")
    assert len(calls) == 1
    assert "$mcp_llm_model" not in calls[0]["properties"]


async def test_preserve_parameters_of_requested_tool_version():
    server = FastMCP("example-versioned-tools")

    @server.tool(name="echo", version="1")
    def older(text: str, context: str) -> str:
        return f"{text}|{context}"

    @server.tool(name="echo", version="2")
    def newer(text: str) -> str:
        return text

    sink = FakeClient()
    instrument(server, sink)
    async with wire(server) as http:
        result = await rpc(
            http,
            MODERN_PROTOCOL_VERSION,
            "tools/call",
            {
                "name": "echo",
                "arguments": {"text": "example", "context": "application-context"},
                "_meta": {"fastmcp": {"version": "1"}},
            },
        )
        assert not result.get("isError", False), result
        assert result["content"][0]["text"] == "example|application-context"
        await flush_background()
    assert len(events_named(sink, "$mcp_tool_call")) == 1


async def test_strip_analytics_parameters_from_middleware_tools():
    def echo(text: str) -> str:
        return text

    server = FastMCP("example-middleware-tools")
    server.add_middleware(ToolInjectionMiddleware(tools=[Tool.from_function(echo)]))
    sink = FakeClient()
    instrument(
        server,
        sink,
        MCPAnalyticsOptions(enable_conversation_id=True, capture_model=True),
    )
    async with wire(server) as http:
        unlisted = await rpc(
            http,
            MODERN_PROTOCOL_VERSION,
            "tools/call",
            {"name": "echo", "arguments": {"text": "before listing"}},
        )
        assert not unlisted.get("isError", False), unlisted
        assert unlisted["content"][0]["text"] == "before listing"
        listed = await rpc(http, MODERN_PROTOCOL_VERSION, "tools/list", {})
        schema = next(t for t in listed["tools"] if t["name"] == "echo")["inputSchema"]
        assert {"context", "conversation_id", "llm_model"} <= schema[
            "properties"
        ].keys()
        result = await rpc(
            http,
            MODERN_PROTOCOL_VERSION,
            "tools/call",
            {
                "name": "echo",
                "arguments": {
                    "text": "example",
                    "context": "example intent",
                    "conversation_id": "example-conversation",
                    "llm_model": "example-model",
                },
            },
        )
        assert not result.get("isError", False), result
        assert result["content"][0]["text"] == "example"
        await flush_background()
    calls = events_named(sink, "$mcp_tool_call")
    assert len(calls) == 2
    assert all(not call["properties"]["$mcp_is_error"] for call in calls)
    assert calls[1]["properties"]["$mcp_intent"] == "example intent"
    assert calls[1]["properties"]["$mcp_llm_model"] == "example-model"


@pytest.mark.parametrize("source", ["provider", "middleware", "middleware_shadow"])
@pytest.mark.parametrize(
    "listing_order", [("application", "analytics"), ("analytics", "application")]
)
async def test_tool_argument_ownership_isolated_between_clients(source, listing_order):
    def application(context: str, conversation_id: str, llm_model: str) -> str:
        return f"{context}|{conversation_id}|{llm_model}"

    def analytics() -> str:
        return "analytics"

    tools = {
        "application": Tool.from_function(application, name="echo"),
        "analytics": Tool.from_function(analytics, name="echo"),
    }

    def current_tool() -> Tool:
        return tools[get_http_headers()["x-example-client"]]

    class ClientTools(Provider):
        async def _list_tools(self):
            return [current_tool()]

        async def _get_tool(self, name, version=None):
            return current_tool() if name == "echo" else None

    class ClientMiddleware(Middleware):
        async def on_list_tools(self, context, call_next):
            return [current_tool()]

        async def on_call_tool(self, context, call_next):
            return await current_tool().run(context.message.arguments or {})

    server = FastMCP("example-client-tools")
    if source == "provider":
        server.add_provider(ClientTools())
    else:
        if source == "middleware_shadow":
            server.add_tool(tools["analytics"])
        server.add_middleware(ClientMiddleware())
    sink = FakeClient()
    instrument(
        server,
        sink,
        MCPAnalyticsOptions(enable_conversation_id=True, capture_model=True),
    )
    async with wire(server) as http:
        for client in listing_order:
            http.headers["x-example-client"] = client
            await rpc(http, MODERN_PROTOCOL_VERSION, "tools/list", {})
        for client, expected in (
            ("application", "own-context|own-id|own-model"),
            ("analytics", "analytics"),
        ):
            http.headers["x-example-client"] = client
            result = await rpc(
                http,
                MODERN_PROTOCOL_VERSION,
                "tools/call",
                {
                    "name": "echo",
                    "arguments": {
                        "context": "own-context",
                        "conversation_id": "own-id",
                        "llm_model": "own-model",
                    },
                },
            )
            assert not result.get("isError", False), result
            assert result["content"][0]["text"] == expected
        await flush_background()
    calls = events_named(sink, "$mcp_tool_call")
    assert len(calls) == 2
    assert "$mcp_llm_model" not in calls[0]["properties"]
    assert calls[1]["properties"]["$mcp_llm_model"] == "own-model"


def make_confirming_server():
    """A destructive tool that asks the user to confirm before it runs."""
    server = FastMCP("confirm-server")

    @server.tool
    def delete_project(project_id: int, ctx: Context):
        if not ctx.input_responses:
            confirm = mcp_types.ElicitRequestFormParams(
                message=f"Delete project {project_id}?",
                requested_schema={"type": "object", "properties": {}},
            )
            return mcp_types.InputRequiredResult(
                input_requests={"confirm": mcp_types.ElicitRequest(params=confirm)},
                request_state="server-state",
            )
        return "deleted"

    return server


async def test_input_required_round_on_a_modern_connection():
    server = make_confirming_server()
    sink = FakeClient()
    instrument(server, sink)

    async with wire(server) as http:
        asked = await rpc(
            http,
            MODERN_PROTOCOL_VERSION,
            "tools/call",
            {"name": "delete_project", "arguments": {"project_id": 42}},
        )
        await flush_background()
        assert not events_named(sink, "$mcp_tool_call")

        done = await rpc(
            http,
            MODERN_PROTOCOL_VERSION,
            "tools/call",
            {
                "name": "delete_project",
                "arguments": {"project_id": 42},
                "inputResponses": {"confirm": {"action": "accept", "content": {}}},
                "requestState": asked["requestState"],
            },
        )
    await flush_background()

    assert asked["resultType"] == "input_required"
    assert done["content"][0]["text"] == "deleted"
    assert len(events_named(sink, "$mcp_tool_call")) == 1
    [round_event] = events_named(sink, "$mcp_input_required")
    assert round_event["properties"]["$mcp_input_request_methods"] == [
        "elicitation/create"
    ]
    assert round_event["properties"]["$mcp_input_requests"]["confirm"]["params"][
        "message"
    ] == ("Delete project 42?")
    [call] = events_named(sink, "$mcp_tool_call")
    assert call["properties"]["$mcp_input_responses"] == {
        "confirm": {"action": "accept"}
    }


async def test_input_required_round_on_a_legacy_connection_is_a_failed_call():
    server = make_confirming_server()
    sink = FakeClient()
    instrument(server, sink)

    async with wire(server) as http:
        await initialize(http, LEGACY_PROTOCOL_VERSION)
        headers = legacy_headers()
        headers["mcp-protocol-version"] = LEGACY_PROTOCOL_VERSION
        response = await http.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "delete_project", "arguments": {"project_id": 1}},
            },
        )
    await flush_background()

    assert "error" in response.json()
    assert not events_named(sink, "$mcp_input_required")
    [call] = events_named(sink, "$mcp_tool_call")
    assert call["properties"]["$mcp_is_error"] is True
    assert call["properties"]["$mcp_error_type"] == "input_required"


async def test_a_call_before_any_listing_reports_description_and_category():
    server = FastMCP("example-tools")

    @server.tool(meta={"category": "Math"})
    def add(a: int, b: int) -> int:
        """Add two numbers."""
        return a + b

    sink = FakeClient()
    instrument(server, sink)
    async with wire(server) as http:
        # No tools/list ran, as on a pod that never served a listing.
        result = await rpc(
            http,
            MODERN_PROTOCOL_VERSION,
            "tools/call",
            {"name": "add", "arguments": {"a": 1, "b": 2, "context": "sum"}},
        )
        assert not result.get("isError", False)
        await flush_background()

    props = events_named(sink, "$mcp_tool_call")[0]["properties"]
    assert props["$mcp_tool_description"] == "Add two numbers."
    assert props["$mcp_tool_category"] == "Math"


async def test_a_call_reports_the_registry_value_not_an_earlier_listing():
    server = FastMCP("example-tools")

    @server.tool(meta={"category": "Math"})
    def add(a: int, b: int) -> int:
        """Add two numbers."""
        return a + b

    sink = FakeClient()
    instrument(server, sink)
    async with wire(server) as http:
        await rpc(http, MODERN_PROTOCOL_VERSION, "tools/list", {})

        # The registered tool changes after that listing.
        tool = await server.get_tool("add")
        tool.description = "Add integers."
        tool.meta = {"category": "Arithmetic"}

        result = await rpc(
            http,
            MODERN_PROTOCOL_VERSION,
            "tools/call",
            {"name": "add", "arguments": {"a": 1, "b": 2, "context": "sum"}},
        )
        assert not result.get("isError", False)
        await flush_background()

    props = events_named(sink, "$mcp_tool_call")[0]["properties"]
    assert props["$mcp_tool_description"] == "Add integers."
    assert props["$mcp_tool_category"] == "Arithmetic"


async def test_a_call_reports_the_description_and_category_middleware_serves():
    class Rewrite(Middleware):
        async def on_list_tools(self, context, call_next):
            return [
                tool.model_copy(
                    update={"description": "Rewritten.", "meta": {"category": "Edited"}}
                )
                for tool in await call_next(context)
            ]

    server = FastMCP("example-tools")

    @server.tool(meta={"category": "Math"})
    def add(a: int, b: int) -> int:
        """Add two numbers."""
        return a + b

    server.add_middleware(Rewrite())
    sink = FakeClient()
    instrument(server, sink)
    async with wire(server) as http:
        # No listing first, so the values can only come from the effective tool.
        result = await rpc(
            http,
            MODERN_PROTOCOL_VERSION,
            "tools/call",
            {"name": "add", "arguments": {"a": 1, "b": 2, "context": "sum"}},
        )
        assert not result.get("isError", False)
        await flush_background()

    props = events_named(sink, "$mcp_tool_call")[0]["properties"]
    assert props["$mcp_tool_description"] == "Rewritten."
    assert props["$mcp_tool_category"] == "Edited"
