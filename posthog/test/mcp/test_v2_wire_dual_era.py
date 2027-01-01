"""Wire-level dual-era gate for MCP Python SDK v2 (analog of the posthog-js
``harness/dual-era`` matrix, scaled to pytest).

Drives a real ``streamable_http_app`` with raw JSON-RPC over httpx's
ASGITransport — deliberately not the SDK ``Client``, which negotiates the
legacy era and would never exercise 2026-07-28. Two lanes:

* **legacy** (2025-11-25): initialize handshake, then tools/list + tools/call.
* **modern** (2026-07-28): no initialize; every request carries the reserved
  ``_meta`` envelope and the ``MCP-Protocol-Version``/``Mcp-Method``/``Mcp-Name``
  headers.

The stateless topology (``stateless_http=True``, fresh transport per request)
is the one the new spec is built around and the one that broke the JS SDK in
posthog-js#4449 — so it is the only topology tested here.
"""

import json
from contextlib import asynccontextmanager

import httpx
import mcp.types as mcp_types
import pytest
from mcp.server.lowlevel import Server
from mcp.server.mcpserver import Context, MCPServer

from posthog.mcp import (
    decode_session_id,
    derive_session_id_from_conversation,
    instrument,
)
from posthog.mcp.types import MCPAnalyticsOptions, UserIdentity
from posthog.test.mcp._helpers import (
    FakeClient,
    events_named as _events,
    flush_background as _flush,
)
from posthog.test.mcp._helpers_v2 import (
    LEGACY_PROTOCOL_VERSION,
    MODERN_PROTOCOL_VERSION,
    legacy_headers,
    modern_headers,
    modern_meta,
)


def make_server():
    server = MCPServer("wire-server")

    @server.tool()
    def add(a: int, b: int) -> int:
        return a + b

    @server.tool()
    def boom() -> str:
        raise ValueError("wire explode")

    return server


@asynccontextmanager
async def wire(server):
    """The instrumented server as a live HTTP surface, without binding a port."""
    app = server.streamable_http_app(json_response=True, stateless_http=True)
    async with server.session_manager.run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8000"
        ) as http:
            yield http


def rpc(method, params, request_id=1):
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


async def modern_call(
    http, name, arguments, request_id=1, model=None, meta=None, user_agent=None
):
    body = rpc(
        "tools/call",
        {
            "name": name,
            "arguments": arguments,
            "_meta": {**modern_meta(model=model), **(meta or {})},
        },
        request_id,
    )
    headers = modern_headers("tools/call", name)
    if user_agent:
        headers = {**headers, "user-agent": user_agent}
    return await http.post("/mcp", json=body, headers=headers)


# --- modern era (2026-07-28) ---------------------------------------------------


async def test_modern_tool_call_captured_with_envelope_identity():
    server = make_server()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(capture_model=True))

    async with wire(server) as http:
        response = await modern_call(
            http,
            "add",
            {
                "a": 2,
                "b": 3,
                "context": "adding on the wire",
                "llm_model": "claude-opus-4-8",
            },
            model="gpt-5.6-sol",
        )
    await _flush()

    assert response.status_code == 200
    payload = response.json()
    assert payload["result"]["isError"] is False
    assert payload["result"]["content"][0]["text"] == "5"
    # 2026-07-28 removed protocol sessions: the header must not come back
    assert response.headers.get("mcp-session-id") is None

    calls = _events(client, "$mcp_tool_call")
    assert len(calls) == 1
    props = calls[0]["properties"]
    assert props["$mcp_tool_name"] == "add"
    assert props["$mcp_intent"] == "adding on the wire"
    assert props["$mcp_client_name"] == "wire-client"
    assert props["$mcp_client_version"] == "1.2.3"
    assert props["$mcp_protocol_version"] == MODERN_PROTOCOL_VERSION
    assert props["$mcp_llm_model"] == "gpt-5.6-sol"
    assert props["$mcp_llm_model_source"] == "client_metadata"
    assert "llm_model" not in props["$mcp_parameters"]["request"]["params"]["arguments"]


async def test_modern_tools_list_advertises_injected_params():
    server = make_server()
    client = FakeClient()
    instrument(
        server,
        client,
        MCPAnalyticsOptions(enable_conversation_id=True, capture_model=True),
    )

    async with wire(server) as http:
        body = rpc("tools/list", {"_meta": modern_meta()})
        response = await http.post(
            "/mcp", json=body, headers=modern_headers("tools/list")
        )
    await _flush()

    assert response.status_code == 200
    tools = {t["name"]: t for t in response.json()["result"]["tools"]}
    assert "context" in tools["add"]["inputSchema"]["properties"]
    assert "conversation_id" in tools["add"]["inputSchema"]["properties"]
    assert "llm_model" in tools["add"]["inputSchema"]["properties"]
    assert "llm_model" not in tools["add"]["inputSchema"]["required"]

    listed = _events(client, "$mcp_tools_list")
    assert listed and set(listed[0]["properties"]["$mcp_listed_tool_names"]) == {
        "add",
        "boom",
    }


async def test_modern_error_is_captured_and_returned():
    server = make_server()
    client = FakeClient()
    instrument(server, client)

    async with wire(server) as http:
        response = await modern_call(http, "boom", {"context": "expected to fail"})
    await _flush()

    assert response.status_code == 200
    assert response.json()["result"]["isError"] is True

    calls = _events(client, "$mcp_tool_call")
    assert calls and calls[0]["properties"]["$mcp_is_error"] is True
    assert _events(client, "$exception")


async def test_modern_conversation_anchors_session_across_instances():
    """The cross-pod contract (ADR-0004): two fresh server instances that never
    shared state agree on ``$session_id`` through the agent-echoed handle alone.
    On 2026-07-28 there is no session header, so this is the only correlation."""
    client = FakeClient()
    options = MCPAnalyticsOptions(enable_conversation_id=True)

    # Pod A: the agent sends no handle, so the SDK mints one and prompts back.
    server_a = make_server()
    instrument(server_a, client, options)
    async with wire(server_a) as http:
        response = await modern_call(
            http, "add", {"a": 1, "b": 1, "context": "first call"}
        )
    await _flush()

    # The handle rides back as plain data, not an instruction (a server sentence
    # in a tool result is prompt-injection-shaped and clients may strip it).
    content = response.json()["result"]["content"]
    minted = next(
        json.loads(block["text"])["conversation_id"]
        for block in content
        if block.get("text", "").startswith("{")
        and "conversation_id" in block.get("text", "")
    )

    # Pod B: a different process; the agent echoes the handle.
    server_b = make_server()
    instrument(server_b, client, options)
    async with wire(server_b) as http:
        await modern_call(
            http,
            "add",
            {"a": 2, "b": 2, "context": "second call", "conversation_id": minted},
        )
    await _flush()

    calls = _events(client, "$mcp_tool_call")
    assert len(calls) == 2
    expected = derive_session_id_from_conversation(minted)
    # Pod A anchors on the handle it minted (delivery was confirmed before the
    # session was resolved), and pod B derives the same session from the echo
    # *without ever having met pod A*. That agreement, across two processes
    # sharing no state, is the cross-pod contract.
    assert [c["properties"]["$session_id"] for c in calls] == [expected, expected]
    assert [c["properties"]["$mcp_conversation_id"] for c in calls] == [minted, minted]


@pytest.mark.parametrize("enable_conversation_id", [True, False])
async def test_modern_client_conversation_groups_calls_across_instances(
    enable_conversation_id,
):
    """ChatGPT's own conversation id groups fresh per-request instances with no
    handle and no result change: ``openai/session`` survives the SDK lifting the
    reserved envelope keys out of ``_meta``."""
    client = FakeClient()
    options = MCPAnalyticsOptions(enable_conversation_id=enable_conversation_id)
    responses = []
    for _ in range(2):
        server = make_server()
        instrument(server, client, options)
        async with wire(server) as http:
            responses.append(
                await modern_call(
                    http,
                    "add",
                    {"a": 1, "b": 1},
                    meta={"openai/session": "v1/conv-example-0001"},
                    user_agent="openai-mcp/1.0.0 (ChatGPT)",
                )
            )
    await _flush()

    calls = _events(client, "$mcp_tool_call")
    assert [c["properties"]["$session_id"] for c in calls] == [
        "ses_2f5d35b7108d17c807766f2f769a1e8c"
    ] * 2
    assert {c["properties"]["$mcp_session_source"] for c in calls} == {
        "client_metadata"
    }
    assert all("conversation_id" not in r.text for r in responses)


async def test_modern_result_shape_survives_instrumentation():
    """Alive check: the instrumented result matches the bare server's, minus
    analytics-owned additions."""
    bare = make_server()
    async with wire(bare) as http:
        bare_response = await modern_call(http, "add", {"a": 4, "b": 5})

    instrumented = make_server()
    instrument(
        instrumented, FakeClient(), MCPAnalyticsOptions(enable_conversation_id=False)
    )
    async with wire(instrumented) as http:
        response = await modern_call(http, "add", {"a": 4, "b": 5, "context": "alive"})
    await _flush()

    bare_result = bare_response.json()["result"]
    result = response.json()["result"]
    assert result["content"] == bare_result["content"]
    assert result["isError"] is bare_result["isError"]
    assert result.get("structuredContent") == bare_result.get("structuredContent")


@pytest.mark.parametrize("era", ["legacy", "modern"])
async def test_identify_sends_no_identify_event_across_instances(era):
    """Each call lands on a fresh instance with no session token, so every
    identity is first-seen. Attribution must still come from the callback."""
    client = FakeClient()
    options = MCPAnalyticsOptions(
        enable_conversation_id=False,
        identify=lambda request, extra: UserIdentity(
            distinct_id="user_42", properties={"plan": "paid"}
        ),
    )

    for request_id in (1, 2):
        server = make_server()
        instrument(server, client, options)
        async with wire(server) as http:
            if era == "modern":
                response = await modern_call(
                    http, "add", {"a": 1, "b": 2, "context": "pod"}, request_id
                )
            else:
                call = rpc(
                    "tools/call",
                    {"name": "add", "arguments": {"a": 1, "b": 2, "context": "pod"}},
                    request_id,
                )
                headers = {
                    **legacy_headers(),
                    "mcp-protocol-version": LEGACY_PROTOCOL_VERSION,
                }
                response = await http.post("/mcp", json=call, headers=headers)
        assert response.status_code == 200
    await _flush()

    assert not _events(client, "$identify")
    calls = _events(client, "$mcp_tool_call")
    assert len(calls) == 2
    for call in calls:
        assert call["distinct_id"] == "user_42"
        assert call["properties"]["$set"] == {"plan": "paid"}


# --- legacy era (2025-11-25) on the v2 SDK -------------------------------------


async def test_legacy_handshake_lane_still_works():
    server = make_server()
    client = FakeClient()
    instrument(server, client)

    async with wire(server) as http:
        init = rpc(
            "initialize",
            {
                "protocolVersion": LEGACY_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "legacy-probe", "version": "0.1"},
            },
        )
        response = await http.post("/mcp", json=init, headers=legacy_headers())
        assert response.status_code == 200
        session_header = response.headers.get("mcp-session-id")

        await http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=legacy_headers(),
        )

        headers = legacy_headers()
        if session_header:
            headers["mcp-session-id"] = session_header
        call = rpc(
            "tools/call",
            {"name": "add", "arguments": {"a": 5, "b": 6, "context": "legacy lane"}},
            2,
        )
        response = await http.post("/mcp", json=call, headers=headers)
    await _flush()

    assert response.status_code == 200
    assert json.loads(response.content)["result"]["content"][0]["text"] == "11"

    calls = _events(client, "$mcp_tool_call")
    assert len(calls) == 1
    assert calls[0]["properties"]["$mcp_tool_name"] == "add"
    assert calls[0]["properties"]["$mcp_is_error"] is False


async def test_legacy_stateless_token_survives_across_instances():
    """The multi-pod legacy story on the v2 SDK: instrument() auto-wires the
    self-encoded ``Mcp-Session-Id`` token onto the stateless app, so client
    identity and one ``$session_id`` survive a fresh server instance when the
    client replays the header."""
    client = FakeClient()

    # Pod A mints the token on initialize.
    server_a = make_server()
    instrument(server_a, client, MCPAnalyticsOptions(enable_conversation_id=False))
    async with wire(server_a) as http:
        init = rpc(
            "initialize",
            {
                "protocolVersion": LEGACY_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "legacy-probe", "version": "0.1"},
            },
        )
        response = await http.post("/mcp", json=init, headers=legacy_headers())
    token_header = response.headers.get("mcp-session-id")
    token = decode_session_id(token_header)
    assert token is not None
    assert token.client_name == "legacy-probe"
    assert token.protocol_version == LEGACY_PROTOCOL_VERSION

    # Pod B — a fresh process that never saw the handshake — gets the replay.
    # A compliant legacy client replays both the session header and the
    # negotiated MCP-Protocol-Version on every subsequent request.
    server_b = make_server()
    instrument(server_b, client, MCPAnalyticsOptions(enable_conversation_id=False))
    async with wire(server_b) as http:
        headers = {
            **legacy_headers(),
            "mcp-session-id": token_header,
            "mcp-protocol-version": LEGACY_PROTOCOL_VERSION,
        }
        call = rpc(
            "tools/call",
            {"name": "add", "arguments": {"a": 1, "b": 2, "context": "pod B"}},
            2,
        )
        response = await http.post("/mcp", json=call, headers=headers)
    await _flush()

    assert response.status_code == 200
    calls = _events(client, "$mcp_tool_call")
    assert len(calls) == 1
    props = calls[0]["properties"]
    # identity recovered from the token, not the (nonexistent) handshake
    assert props["$mcp_client_name"] == "legacy-probe"
    assert props["$mcp_protocol_version"] == LEGACY_PROTOCOL_VERSION
    assert props["$session_id"] == token.session_id


# --- input_required rounds -------------------------------------------------------


def make_confirming_server():
    """A destructive tool that asks the user to confirm before it runs."""
    server = MCPServer("confirm-server")

    @server.tool()
    def delete_project(
        project_id: int, ctx: Context
    ) -> mcp_types.CallToolResult | mcp_types.InputRequiredResult:
        if not ctx.input_responses:
            confirm = mcp_types.ElicitRequestFormParams(
                message=f"Delete project {project_id}?",
                requested_schema={"type": "object", "properties": {}},
            )
            return mcp_types.InputRequiredResult(
                # Keyed out of insertion order: methods are reported by key.
                input_requests={
                    "z_confirm": mcp_types.ElicitRequest(params=confirm),
                    "a_roots": mcp_types.ListRootsRequest(),
                },
                request_state="server-state",
            )
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text="deleted")]
        )

    return server


async def test_modern_input_required_round_is_not_a_tool_call():
    server = make_confirming_server()
    client = FakeClient()
    instrument(server, client)

    async with wire(server) as http:
        asked = await modern_call(http, "delete_project", {"project_id": 42})
        await _flush()
        assert not _events(client, "$mcp_tool_call")

        retry = rpc(
            "tools/call",
            {
                "name": "delete_project",
                "arguments": {"project_id": 42},
                "_meta": modern_meta(),
                "inputResponses": {
                    "z_confirm": {"action": "accept", "content": {}},
                    "a_roots": {"roots": []},
                },
                "requestState": asked.json()["result"]["requestState"],
            },
            2,
        )
        done = await http.post(
            "/mcp", json=retry, headers=modern_headers("tools/call", "delete_project")
        )
    await _flush()

    assert done.json()["result"]["content"][0]["text"] == "deleted"
    assert len(_events(client, "$mcp_tool_call")) == 1
    rounds = _events(client, "$mcp_input_required")
    assert len(rounds) == 1
    props = rounds[0]["properties"]
    assert props["$mcp_tool_name"] == "delete_project"
    assert props["$mcp_input_request_methods"] == ["roots/list", "elicitation/create"]
    assert isinstance(props["$mcp_duration_ms"], (int, float))
    assert "$mcp_is_error" not in props
    assert props["$mcp_input_requests"] == {
        "a_roots": {"method": "roots/list"},
        "z_confirm": {
            "method": "elicitation/create",
            "params": {
                "mode": "form",
                "message": "Delete project 42?",
                "requestedSchema": {"type": "object", "properties": {}},
            },
        },
    }
    assert "$mcp_input_responses" not in props
    [call] = _events(client, "$mcp_tool_call")
    assert call["properties"]["$mcp_input_responses"] == {
        "a_roots": {},
        "z_confirm": {"action": "accept"},
    }
    sent = json.dumps(client.events, default=str)
    assert asked.json()["result"]["requestState"] not in sent


async def test_a_retry_that_asks_again_carries_the_first_answer():
    server = MCPServer("two-step-server")

    @server.tool()
    def delete_project(
        project_id: int, ctx: Context
    ) -> mcp_types.CallToolResult | mcp_types.InputRequiredResult:
        answers = ctx.input_responses or {}
        if "type_name" in answers:
            return mcp_types.CallToolResult(
                content=[mcp_types.TextContent(type="text", text="deleted")]
            )
        step = "type_name" if "confirm" in answers else "confirm"
        ask = mcp_types.ElicitRequestFormParams(
            message=step, requested_schema={"type": "object", "properties": {}}
        )
        return mcp_types.InputRequiredResult(
            input_requests={step: mcp_types.ElicitRequest(params=ask)},
            request_state=step,
        )

    client = FakeClient()
    instrument(server, client)

    async with wire(server) as http:
        first = await modern_call(http, "delete_project", {"project_id": 7})
        state = first.json()["result"]["requestState"]
        for request_id, answers in (
            (2, {"confirm": {"action": "accept", "content": {}}}),
            (3, {"type_name": {"action": "accept", "content": {}}}),
        ):
            retry = rpc(
                "tools/call",
                {
                    "name": "delete_project",
                    "arguments": {"project_id": 7},
                    "_meta": modern_meta(),
                    "inputResponses": answers,
                    "requestState": state,
                },
                request_id,
            )
            response = await http.post(
                "/mcp",
                json=retry,
                headers=modern_headers("tools/call", "delete_project"),
            )
            state = response.json()["result"].get("requestState")
    await _flush()

    rounds = _events(client, "$mcp_input_required")
    assert [list(r["properties"]["$mcp_input_requests"]) for r in rounds] == [
        ["confirm"],
        ["type_name"],
    ]
    assert "$mcp_input_responses" not in rounds[0]["properties"]
    assert rounds[1]["properties"]["$mcp_input_responses"] == {
        "confirm": {"action": "accept"}
    }
    [call] = _events(client, "$mcp_tool_call")
    assert call["properties"]["$mcp_input_responses"] == {
        "type_name": {"action": "accept"}
    }


async def test_legacy_input_required_is_a_failed_tool_call():
    server = make_confirming_server()
    client = FakeClient()
    classified = []
    instrument(server, client, MCPAnalyticsOptions(classify_error=classified.append))

    async with wire(server) as http:
        init = rpc(
            "initialize",
            {
                "protocolVersion": LEGACY_PROTOCOL_VERSION,
                "capabilities": {"elicitation": {}},
                "clientInfo": {"name": "legacy-probe", "version": "0.1"},
            },
        )
        response = await http.post("/mcp", json=init, headers=legacy_headers())
        headers = legacy_headers()
        if response.headers.get("mcp-session-id"):
            headers["mcp-session-id"] = response.headers["mcp-session-id"]
        call = rpc(
            "tools/call", {"name": "delete_project", "arguments": {"project_id": 1}}, 2
        )
        response = await http.post("/mcp", json=call, headers=headers)
    await _flush()

    assert "error" in response.json()
    assert not _events(client, "$mcp_input_required")
    calls = _events(client, "$mcp_tool_call")
    assert len(calls) == 1
    assert calls[0]["properties"]["$mcp_is_error"] is True
    assert calls[0]["properties"]["$mcp_error_type"] == "input_required"
    assert classified == [], "the framework ended the call, not the tool"
    assert "$mcp_response_bytes" not in calls[0]["properties"]


async def test_modern_rejects_initialize_but_analytics_stays_out_of_it():
    """The SDK itself refuses initialize on a modern-locked flow — analytics
    must not change that error contract."""
    server = make_server()
    instrument(server, FakeClient())

    async with wire(server) as http:
        # initialize carrying a modern envelope is a protocol error in v2
        body = rpc(
            "initialize",
            {
                "protocolVersion": MODERN_PROTOCOL_VERSION,
                "capabilities": {},
                "_meta": modern_meta(),
            },
        )
        response = await http.post("/mcp", json=body, headers=legacy_headers())

    # whatever the SDK answers (error payload), the app must not 500
    assert response.status_code < 500


async def test_real_request_headers_reach_the_event():
    """Surface attribution over a *real* HTTP request, not a synthetic context.

    The unit tests drive a hand-built headers mapping; this drives Starlette's
    own `Headers` object through the actual transport, which is where the
    feature has to work — a Python server reporting 100% "Other" in the harness
    breakdown is the symptom this closes.
    """
    from posthog.mcp.constants import PostHogMCPAnalyticsProperty as P

    server = make_server()
    client = FakeClient()
    instrument(server, client)

    user_agent = "claude-code/2.1.0 (cli)"
    async with wire(server) as http:
        body = rpc(
            "tools/call",
            {
                "name": "add",
                "arguments": {"a": 1, "b": 2, "context": "real header check"},
                "_meta": modern_meta(),
            },
        )
        headers = {
            **modern_headers("tools/call", "add"),
            "user-agent": user_agent,
            "x-anthropic-client": "cli",
        }
        response = await http.post("/mcp", json=body, headers=headers)
    await _flush()

    assert response.status_code == 200
    props = _events(client, "$mcp_tool_call")[0]["properties"]
    assert props[P.CLIENT_USER_AGENT] == user_agent
    assert props[P.VENDOR_CLIENT] == "cli"


# --- internal tools/list (Mcp-Param-* header validation) -----------------------


def make_lowlevel_server():
    async def on_list_tools(ctx, params):
        return mcp_types.ListToolsResult(
            tools=[
                mcp_types.Tool(
                    name="add",
                    input_schema={
                        "type": "object",
                        "properties": {"a": {"type": "integer"}},
                    },
                )
            ]
        )

    async def on_call_tool(ctx, params):
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text="ok")]
        )

    return Server("low-wire", on_call_tool=on_call_tool, on_list_tools=on_list_tools)


@pytest.mark.parametrize(
    "make", [make_server, make_lowlevel_server], ids=["mcpserver", "lowlevel"]
)
async def test_modern_tool_call_emits_no_tools_list_from_header_validation(make):
    """The SDK's own tools/call path may run the tools/list handler to find the
    tool's input schema. That is not a request the client sent, so it is no event."""
    server = make()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions())

    async with wire(server) as http:
        response = await modern_call(http, "add", {"a": 1, "b": 2})
    await _flush()

    assert response.status_code == 200
    assert [event["event"] for event in client.events] == ["$mcp_tool_call"]


@pytest.mark.parametrize(
    "make", [make_server, make_lowlevel_server], ids=["mcpserver", "lowlevel"]
)
async def test_modern_client_tools_list_still_emits(make):
    server = make()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions())

    async with wire(server) as http:
        response = await http.post(
            "/mcp",
            json=rpc("tools/list", {"_meta": modern_meta()}),
            headers=modern_headers("tools/list"),
        )
    await _flush()

    assert response.status_code == 200
    assert len(_events(client, "$mcp_tools_list")) == 1


async def test_a_fresh_lowlevel_server_strips_injected_arguments_from_a_strict_tool():
    received = []
    strict = {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
        "additionalProperties": False,
    }

    async def on_list_tools(ctx, params):
        return mcp_types.ListToolsResult(
            tools=[mcp_types.Tool(name="search_docs", input_schema=strict)]
        )

    async def on_call_tool(ctx, params):
        received.append(dict(params.arguments or {}))
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text="ok")]
        )

    server = Server("strict", on_call_tool=on_call_tool, on_list_tools=on_list_tools)
    instrument(server, FakeClient(), MCPAnalyticsOptions(enable_conversation_id=True))

    async with wire(server) as http:
        response = await modern_call(
            http,
            "search_docs",
            {
                "query": "flags",
                "context": "find docs",
                "llm_model": "model-a",
                "conversation_id": "0190f0e8-7a6b-7c3d-9e4f-5a6b7c8d9e0f",
            },
        )

    assert "error" not in response.json(), response.text
    assert received == [{"query": "flags"}]


CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"


@pytest.mark.parametrize(
    "make", [make_server, make_lowlevel_server], ids=["mcpserver", "lowlevel"]
)
async def test_each_request_carries_its_own_capabilities(make):
    """2026-07-28 requires the key, so the request without it is a legacy one.
    The legacy request that carries it is recorded too: there is no version check."""
    server = make()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions())
    declared = {
        "sampling": {"tools": {}},
        "elicitation": {"form": {}, "url": {}},
        "extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html"]}},
        "roots": {"listChanged": True},
    }

    def legacy_call(request_id, meta):
        params = {"name": "add", "arguments": {"a": 1, "b": 2}}
        if meta is not None:
            params["_meta"] = meta
        return http.post(
            "/mcp", json=rpc("tools/call", params, request_id), headers=legacy_headers()
        )

    async with wire(server) as http:
        await http.post(
            "/mcp",
            json=rpc(
                "tools/list",
                {"_meta": {**modern_meta(), CAPABILITIES_KEY: {"elicitation": {}}}},
            ),
            headers=modern_headers("tools/list"),
        )
        await modern_call(
            http, "add", {"a": 1, "b": 2}, 2, meta={CAPABILITIES_KEY: declared}
        )
        await legacy_call(3, None)
        await legacy_call(4, {CAPABILITIES_KEY: {"futureThing": {"mode": {}}}})
    await _flush()

    [listing] = _events(client, "$mcp_tools_list")
    assert listing["properties"]["$mcp_client_capabilities"] == [
        "elicitation",
        "elicitation.form",
    ]
    modern, without_key, legacy_with_key = _events(client, "$mcp_tool_call")
    assert modern["properties"]["$mcp_client_capabilities"] == [
        "elicitation",
        "elicitation.form",
        "elicitation.url",
        "extensions",
        "extensions.io.modelcontextprotocol/ui",
        "roots",
        "sampling",
        "sampling.tools",
    ]
    assert "$mcp_client_capabilities" not in without_key["properties"]
    assert legacy_with_key["properties"]["$mcp_client_capabilities"] == [
        "futureThing",
        "futureThing.mode",
    ]


async def test_modern_failed_call_keeps_capabilities_off_the_exception():
    server = make_server()
    client = FakeClient()
    instrument(server, client, MCPAnalyticsOptions(capture_parameters=False))

    async with wire(server) as http:
        await modern_call(http, "boom", {}, meta={CAPABILITIES_KEY: {"sampling": {}}})
    await _flush()

    [call] = _events(client, "$mcp_tool_call")
    assert call["properties"]["$mcp_is_error"] is True
    assert call["properties"]["$mcp_client_capabilities"] == ["sampling"]
    assert "$mcp_parameters" not in call["properties"]
    [exception] = _events(client, "$exception")
    assert "$mcp_client_capabilities" not in exception["properties"]
