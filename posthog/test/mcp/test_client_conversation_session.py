"""Client conversation ids, per the spec's "Session identity" requirement: a
recognized client's own id in a tool call's ``_meta`` sets the session, ahead of
any handle or transport session. Every call lands on fresh server state, as on a
per-request stateless server. Session ids below are the spec's vectors, which
posthog-js reproduces too. Runs under both MCP majors."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jsonschema
import pytest
from pydantic import BaseModel, ConfigDict

from posthog.mcp import McpAnalytics, PostHogMCP
from posthog.mcp._client_conversation import (
    CLIENT_CONVERSATION_ROWS,
    ClientConversation,
    read_client_conversation,
    recognize_client,
)
from posthog.mcp._instrumentation import prepare_request, start_tool_call_lifecycle
from posthog.mcp._internal import MCPAnalyticsData, set_server_tracking_data
from posthog.mcp._posthog_events import build_posthog_capture_events
from posthog.mcp._sink import McpEventSink
from posthog.mcp.session import (
    derive_session_id_from_client_conversation,
    derive_session_id_from_mcp_session,
    new_session_id,
    resolve_session_id_with_source,
)
from posthog.mcp.session_token import SessionTokenPayload
from posthog.mcp.request_headers import get_request_headers
from posthog.mcp.types import (
    CollectFeedbackOptions,
    MCPAnalyticsOptions,
    UserIdentity,
)
from posthog.test.mcp._helpers import (
    FakeClient,
    events_named as _events,
    flush_background as _flush,
)
from posthog.test.mcp.test_initialize_handshake import BASE_HEADERS, KINDS, fleet, rpc

CHATGPT = "openai-mcp/1.0.0 (ChatGPT)"
CODEX = "codex-mcp-client/0.50.0"
OTHER = "example-client/1.0"
CHATGPT_ID = "v1/conv-example-0001"
CHATGPT_META = {"openai/session": CHATGPT_ID}
CHATGPT_SESSION = "ses_2f5d35b7108d17c807766f2f769a1e8c"
CODEX_ID = "019A4F2E-1C3D-7B8A-9E0F-1A2B3C4D5E6F"
CODEX_SESSION = "ses_0fdf126b8e2c1f9689ca12f3dd3383e6"
VSCODE_ID = "3f1c2b7e-8d4a-4c6b-9a1e-5f2d7c8b9a0e"
VSCODE_SESSION = "ses_0571acb894e6753d33e37e5c2b327c59"
HANDLE = "0190f0e8-7a6b-7c3d-9e4f-5a6b7c8d9e0f"
HANDLE_SESSION = "ses_6df45f0102a182bcd5e8dd5dad6c65a0"
OPENAI_ID = "v1/conv-example-0002"
OPENAI_SESSION = "ses_2f5d376a108d1c81981437baef65d7fd"
CLAUDE_ID = "conv-example-0003"
CLAUDE_SESSION = "ses_c17a08a8c1b6d9f73938338cab87f78f"
CURSOR_ID = "conv-example-0004"
CURSOR_SESSION = "ses_881d659a466ca5f7ff38c86ae42f638f"
VSCODE_CLIENT_INFO = {
    "io.modelcontextprotocol/clientInfo": {"name": "Visual Studio Code"},
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
}


class FakeServer:
    """A weak-referenceable stand-in for the server key tracking state hangs off."""


def http_extra(user_agent=None, query=None, **headers):
    """An HTTP request's ``extra``, or a stdio one (no request) without a user agent."""
    if not user_agent and not headers:
        return {}
    if user_agent:
        headers["user-agent"] = user_agent
    request = SimpleNamespace(headers=headers, query_params=query or {})
    return {"ctx": SimpleNamespace(request=request)}


def fresh_data(client=None, enable_conversation_id=True):
    return MCPAnalyticsData(
        options=MCPAnalyticsOptions(enable_conversation_id=enable_conversation_id),
        sink=McpEventSink(client or FakeClient()),
        session_id=new_session_id(),
    )


def start_call(
    data,
    *,
    user_agent=None,
    meta=None,
    arguments=None,
    client_name=None,
    mcp_session_id=None,
    token=None,
    user=None,
    query=None,
):
    return start_tool_call_lifecycle(
        data,
        name="search_docs",
        arguments=arguments or {},
        request_meta=meta,
        allow_self_reported_model=True,
        mcp_session_id=mcp_session_id,
        token=token,
        client_name=client_name,
        client_version=None,
        protocol_version=None,
        extra=http_extra(user_agent, query, **({"x-user": user} if user else {})),
    )


async def call_on_fresh_pod(enable_conversation_id=True, **call_input):
    client = FakeClient()
    call = start_call(fresh_data(client, enable_conversation_id), **call_input)
    await call.record_result(
        {"content": []},
        1.0,
        conversation_id_delivered=bool(call.minted_conversation_id),
    )
    await _flush()
    (event,) = _events(client, "$mcp_tool_call")
    return call, event["properties"]


@pytest.mark.parametrize(
    ("user_agent", "client_name", "expected"),
    [
        ("openai-mcp/1.0.0 (ChatGPT)", None, ("openai/session", True)),
        ("openai-mcp/1.0.0 ( chatgpt; web)", None, ("openai/session", True)),
        ("openai-mcp/1.0.0 (Codex)", None, ("openai/session", False)),
        ("OpenAI-MCP/1.0.0 (ChatGPT-Agent)", None, ("openai/session", False)),
        ("openai-mcp/1.0.0", "codex-mcp-client", ("openai/session", False)),
        ("Mozilla/5.0 openai-mcp/1.0.0 (ChatGPT)", None, None),
        ("CODEX-MCP-CLIENT/0.50.0", None, ("sessionId", False)),
        (None, "codex-mcp-client", ("sessionId", False)),
        ("Visual Studio Code/1.105.0", None, ("vscode.conversationId", False)),
        (None, "visual studio code - insiders", ("vscode.conversationId", False)),
        (CHATGPT, "codex-mcp-client", ("openai/session", True)),
        ("Claude-User", None, ("com.anthropic/session", False)),
        ("claude-code/2.0.0", None, ("com.anthropic/session", False)),
        (None, "Anthropic/ClaudeAI", ("com.anthropic/session", False)),
        (None, "claude-code", ("com.anthropic/session", False)),
        ("Claude-User-Agent/1.0", None, None),
        ("cursor/2.0.0", None, ("gen_ai.conversation.id", False)),
        (None, "Cursor", ("gen_ai.conversation.id", False)),
        (None, "cursor-vscode", ("gen_ai.conversation.id", False)),
        ("Cursor", None, None),
        (OTHER, None, None),
    ],
)
def test_recognize_client(user_agent, client_name, expected):
    row = recognize_client(user_agent, client_name)
    assert ((row.key, row.handle_free) if row else None) == expected


@pytest.mark.parametrize(
    ("row", "meta", "expected"),
    [
        (0, {"openai/session": "x" * 128}, "x" * 128),
        (0, {"openai/session": " ~"}, " ~"),
        (0, {"openai/session": "x" * 129}, None),
        (0, {"openai/session": ""}, None),
        (0, {"openai/session": "chat-é"}, None),
        (0, {"openai/session": "tab\there"}, None),
        (0, {"openai/session": 42}, None),
        (0, "openai/session", None),
        (1, {"openai/session": OPENAI_ID}, OPENAI_ID),
        (2, {"sessionId": CODEX_ID}, CODEX_ID.lower()),
        (2, {"sessionId": "00000000-0000-0000-0000-000000000000"}, None),
        (2, {"sessionId": "not-a-uuid"}, None),
        (3, {"vscode.conversationId": "chat-1"}, None),
        (4, {"com.anthropic/session": "x" * 128}, "x" * 128),
        (4, {"com.anthropic/session": "x" * 129}, None),
        (4, {"com.anthropic/session": "sess\n01"}, None),
        (5, {"gen_ai.conversation.id": CURSOR_ID}, CURSOR_ID),
        (5, {"gen_ai.conversation.id": ""}, None),
        (5, {"com.anthropic/session": CLAUDE_ID}, None),
    ],
)
def test_read_client_conversation(row, meta, expected):
    conversation = read_client_conversation(CLIENT_CONVERSATION_ROWS[row], meta)
    assert (conversation.id if conversation else None) == expected


@pytest.mark.parametrize(
    ("key", "value", "session_id"),
    [
        ("openai/session", CHATGPT_ID, CHATGPT_SESSION),
        ("sessionId", CODEX_ID.lower(), CODEX_SESSION),
        ("vscode.conversationId", VSCODE_ID, VSCODE_SESSION),
        ("openai/session", OPENAI_ID, OPENAI_SESSION),
        ("com.anthropic/session", CLAUDE_ID, CLAUDE_SESSION),
        ("com.anthropic/session", "x" * 128, "ses_fb723fab90ff245e513b2b33fb55249e"),
        ("gen_ai.conversation.id", CURSOR_ID, CURSOR_SESSION),
    ],
)
def test_derivation_matches_the_spec_vectors(key, value, session_id):
    assert derive_session_id_from_client_conversation(key, value) == session_id


@pytest.mark.parametrize("enable_conversation_id", [True, False])
@pytest.mark.parametrize(
    ("call_input", "session_id"),
    [
        ({"user_agent": CHATGPT, "meta": CHATGPT_META}, CHATGPT_SESSION),
        ({"user_agent": CODEX, "meta": {"sessionId": CODEX_ID}}, CODEX_SESSION),
        (
            {"client_name": "codex-mcp-client", "meta": {"sessionId": CODEX_ID}},
            CODEX_SESSION,
        ),
        (
            {"meta": {**VSCODE_CLIENT_INFO, "vscode.conversationId": VSCODE_ID}},
            VSCODE_SESSION,
        ),
        (
            {
                "user_agent": "Visual Studio Code - Insiders/1.106.0",
                "meta": {"vscode.conversationId": VSCODE_ID},
            },
            VSCODE_SESSION,
        ),
        (
            {
                "user_agent": "openai-mcp/1.0.0 (Codex)",
                "meta": {"openai/session": OPENAI_ID, "sessionId": CODEX_ID},
            },
            OPENAI_SESSION,
        ),
        (
            {"user_agent": "Claude-User", "meta": {"com.anthropic/session": CLAUDE_ID}},
            CLAUDE_SESSION,
        ),
        (
            {
                "client_name": "claude-code",
                "meta": {"com.anthropic/session": CLAUDE_ID},
            },
            CLAUDE_SESSION,
        ),
        (
            {
                "user_agent": "Cursor/2.0.0",
                "meta": {"gen_ai.conversation.id": CURSOR_ID},
            },
            CURSOR_SESSION,
        ),
        (
            {
                "meta": {
                    "io.modelcontextprotocol/clientInfo": {"name": "cursor-vscode"},
                    "gen_ai.conversation.id": CURSOR_ID,
                }
            },
            CURSOR_SESSION,
        ),
    ],
    ids=[
        "chatgpt",
        "codex ua",
        "codex name",
        "vscode meta name",
        "insiders ua",
        "other openai ua",
        "claude ua",
        "claude code name",
        "cursor ua",
        "cursor meta name",
    ],
)
async def test_a_client_conversation_id_sets_the_session_without_a_handle(
    call_input, session_id, enable_conversation_id
):
    call, props = await call_on_fresh_pod(enable_conversation_id, **call_input)

    assert not call.minted_conversation_id
    assert call.virtual_result_texts("ok") == ["ok"]
    assert props["$session_id"] == session_id
    assert props["$mcp_session_source"] == "client_metadata"
    assert "$mcp_conversation_id" not in props


@pytest.mark.parametrize(
    "carried",
    [
        {"arguments": {"conversation_id": HANDLE}},
        {"mcp_session_id": "transport"},
        {"token": SessionTokenPayload(session_id="ses_token")},
    ],
    ids=["conversation handle", "transport session id", "session token"],
)
async def test_a_client_conversation_id_wins_over(carried):
    call, props = await call_on_fresh_pod(
        user_agent=CHATGPT, meta=CHATGPT_META, **carried
    )

    assert call.conversation_id is None
    assert props["$session_id"] == CHATGPT_SESSION
    assert props["$mcp_session_source"] == "client_metadata"
    assert "$mcp_conversation_id" not in props


@pytest.mark.parametrize(
    ("user_agent", "meta"),
    [
        (CODEX, {"sessionId": "not-a-uuid"}),
        (CODEX, {"sessionId": "00000000-0000-0000-0000-000000000000"}),
        (CODEX, None),
        ("openai-mcp/1.0.0", None),
        ("Claude-User", {"com.anthropic/session": ""}),
        ("Claude-User", {"com.anthropic/session": "x" * 129}),
        ("Claude-User", {"com.anthropic/session": "conv-éxample"}),
        ("Claude-User", {"com.anthropic/session": 42}),
        ("claude-code/2.0.0", None),
        ("Claude-User", {"gen_ai.conversation.id": CURSOR_ID}),
        ("Cursor/2.0.0", {"com.anthropic/session": CLAUDE_ID}),
        ("Cursor/2.0.0", None),
    ],
    ids=[
        "codex not a uuid",
        "codex nil uuid",
        "codex absent",
        "other openai absent",
        "claude empty",
        "claude too long",
        "claude non-ascii",
        "claude not a string",
        "claude code absent",
        "claude sending cursor's key",
        "cursor sending claude's key",
        "cursor absent",
    ],
)
async def test_an_invalid_or_absent_id_falls_back_to_a_handle(user_agent, meta):
    call, props = await call_on_fresh_pod(user_agent=user_agent, meta=meta)

    assert call.minted_conversation_id
    assert props["$mcp_session_source"] == "conversation"


@pytest.mark.parametrize(
    "meta",
    [{"openai/session": ""}, {"openai/session": "x" * 129}, None],
    ids=["empty", "too long", "absent"],
)
async def test_a_handle_free_client_is_minted_no_handle(meta):
    first, first_props = await call_on_fresh_pod(user_agent=CHATGPT, meta=meta)
    second, second_props = await call_on_fresh_pod(user_agent=CHATGPT, meta=meta)

    assert not first.minted_conversation_id and not second.minted_conversation_id
    assert first.virtual_result_texts("ok") == ["ok"]
    assert first_props["$session_id"] != second_props["$session_id"]
    assert first_props["$mcp_session_source"] == "generated"


async def test_a_handle_free_client_still_counts_an_echoed_handle():
    call, props = await call_on_fresh_pod(
        user_agent=CHATGPT, arguments={"conversation_id": HANDLE}
    )

    assert props["$session_id"] == HANDLE_SESSION
    assert not call.mirrors_output_instructions


async def test_a_key_is_read_only_from_the_client_that_defines_it():
    call, props = await call_on_fresh_pod(
        user_agent=OTHER, meta={"sessionId": CODEX_ID, **CHATGPT_META}
    )

    assert call.minted_conversation_id
    assert props["$session_id"] not in (CODEX_SESSION, CHATGPT_SESSION)


async def test_a_client_conversation_never_touches_shared_state():
    data = MCPAnalyticsData(options=MCPAnalyticsOptions(), session_id="ses_memory")
    before = (data.session_id, data.session_source, data.last_activity)

    resolved = await resolve_session_id_with_source(
        data,
        "transport",
        client_conversation=ClientConversation("openai/session", CHATGPT_ID),
    )

    assert resolved == (CHATGPT_SESSION, "client_metadata")
    assert (data.session_id, data.session_source, data.last_activity) == before


@pytest.mark.parametrize(
    ("gaps", "rotated"), [([20, 20], False), ([40, 1], True)], ids=["keeps", "rotates"]
)
async def test_calls_grouped_by_a_client_id_count_as_connection_activity(gaps, rotated):
    client = FakeClient()
    data = fresh_data(client, enable_conversation_id=False)

    async def call(meta=None):
        lifecycle = start_call(data, client_name="codex-mcp-client", meta=meta)
        await lifecycle.prime_session()
        await lifecycle.record_result(
            {"content": []}, 1.0, conversation_id_delivered=False
        )

    await call()
    data.last_activity -= timedelta(minutes=gaps[0])
    await call({"sessionId": CODEX_ID})
    data.last_activity -= timedelta(minutes=gaps[1])
    await call()
    await _flush()

    first, grouped, last = (e["properties"] for e in _events(client, "$mcp_tool_call"))
    assert grouped["$session_id"] == CODEX_SESSION
    assert last["$mcp_session_source"] == "generated"
    assert (last["$session_id"] == first["$session_id"]) is not rotated


async def test_chatgpt_calls_on_a_shared_http_pod_keep_no_session_alive():
    client = FakeClient()
    data = fresh_data(client, enable_conversation_id=False)

    async def call(**call_input):
        lifecycle = start_call(data, **call_input)
        await lifecycle.prime_session()
        await lifecycle.record_result(
            {"content": []}, 1.0, conversation_id_delivered=False
        )

    await call(user_agent=OTHER)
    for _ in range(3):
        data.last_activity = datetime.now(timezone.utc) - timedelta(minutes=20)
        await call(user_agent=CHATGPT, meta=CHATGPT_META)
    await call(user_agent="another-client/2.0")
    await _flush()

    calls = [e["properties"] for e in _events(client, "$mcp_tool_call")]
    assert calls[0]["$session_id"] != calls[-1]["$session_id"]


async def test_a_long_call_grouped_by_a_client_id_keeps_the_connection_alive():
    client = FakeClient()
    data = fresh_data(client, enable_conversation_id=False)

    async def call(meta=None, lasts=0):
        lifecycle = start_call(data, client_name="codex-mcp-client", meta=meta)
        await lifecycle.prime_session()
        data.last_activity -= timedelta(minutes=lasts)
        await lifecycle.record_result(
            {"content": []}, 1.0, conversation_id_delivered=False
        )

    await call()
    await call({"sessionId": CODEX_ID}, lasts=40)
    await call()
    await _flush()

    first, _, last = (e["properties"] for e in _events(client, "$mcp_tool_call"))
    assert last["$session_id"] == first["$session_id"]


def identify_by_user_header(request, extra):
    who = (get_request_headers(extra) or {}).get("x-user")
    return UserIdentity(distinct_id=who, properties={f"{who}_only": "present"})


def shared_http_server(client, enable_conversation_id=True):
    key = FakeServer()
    data = MCPAnalyticsData(
        options=MCPAnalyticsOptions(
            enable_conversation_id=enable_conversation_id,
            identify=identify_by_user_header,
        ),
        sink=McpEventSink(client),
        session_id=new_session_id(),
    )
    set_server_tracking_data(key, data)
    return key, data


async def run_call(data, **call_input):
    lifecycle = start_call(data, **call_input)
    await lifecycle.prime_session()
    await lifecycle.record_result(
        {"content": []},
        1.0,
        conversation_id_delivered=bool(lifecycle.minted_conversation_id),
    )


@pytest.mark.parametrize(
    "bob_token",
    [None, SessionTokenPayload(session_id="ses_bob")],
    ids=["bob without a token", "bob with his own token"],
)
async def test_custom_capture_in_a_metadata_call_is_not_the_previous_callers(
    bob_token,
):
    client = FakeClient()
    key, data = shared_http_server(client, enable_conversation_id=False)
    await run_call(
        data,
        user_agent=OTHER,
        user="alice",
        token=SessionTokenPayload(session_id="ses_alice"),
    )

    bob = start_call(
        data, user_agent=CHATGPT, user="bob", meta=CHATGPT_META, token=bob_token
    )
    with bob.in_tool(await bob.prime_session()):
        await McpAnalytics(key).capture("inside_tool")
    await bob.record_result({"content": []}, 1.0, conversation_id_delivered=False)
    await _flush()

    (event,) = _events(client, "inside_tool")
    assert event["distinct_id"] == "bob"
    assert "alice_only" not in json.dumps(event["properties"])
    assert event["properties"]["$session_id"] == CHATGPT_SESSION


@pytest.mark.parametrize(
    "alice_call",
    [
        {"user_agent": CHATGPT},
        {"user_agent": CHATGPT, "meta": CHATGPT_META},
        {"user_agent": OTHER, "arguments": {"conversation_id": HANDLE}},
        {"user_agent": OTHER},
    ],
    ids=["no id", "a client id", "an echoed handle", "a minted handle"],
)
async def test_custom_capture_keeps_its_callers_session_while_another_call_completes(
    alice_call,
):
    client = FakeClient()
    key, data = shared_http_server(client)
    alice_primed, bob_done = asyncio.Event(), asyncio.Event()

    async def alice():
        lifecycle = start_call(data, user="alice", **alice_call)
        with lifecycle.in_tool(await lifecycle.prime_session()):
            alice_primed.set()
            await bob_done.wait()
            await McpAnalytics(key).capture("inside_tool")
        await lifecycle.record_result(
            {"content": []},
            1.0,
            conversation_id_delivered=bool(lifecycle.minted_conversation_id),
        )

    async def bob():
        await alice_primed.wait()
        await run_call(data, user_agent=CHATGPT, user="bob")
        bob_done.set()

    await asyncio.gather(asyncio.create_task(alice()), asyncio.create_task(bob()))
    await _flush()

    (event,) = _events(client, "inside_tool")
    calls = {
        e["distinct_id"]: e["properties"] for e in _events(client, "$mcp_tool_call")
    }
    assert event["distinct_id"] != "bob"
    assert "bob_only" not in json.dumps(event["properties"])
    assert event["properties"]["$session_id"] == calls["alice"]["$session_id"]
    assert event["properties"]["$session_id"] != calls["bob"]["$session_id"]


@pytest.mark.parametrize(
    "outcome", ["delivered", "undelivered", "raised"], ids=lambda o: o
)
@pytest.mark.parametrize("late", [False, True], ids=["in the tool", "after it settles"])
async def test_a_custom_event_on_a_minted_handle_takes_its_calls_final_session(
    outcome, late
):
    client = FakeClient()
    key, data = shared_http_server(client)
    lifecycle = start_call(data, user_agent=OTHER, user="alice")
    assert lifecycle.minted_conversation_id
    settled = asyncio.Event()

    async def capture_once_settled():
        await settled.wait()
        await McpAnalytics(key).capture("inside_tool")

    background = None
    try:
        with lifecycle.in_tool(await lifecycle.prime_session()):
            if late:
                background = asyncio.create_task(capture_once_settled())
            else:
                await McpAnalytics(key).capture("inside_tool")
        if outcome == "raised":
            await lifecycle.record_error(RuntimeError("boom"), 1.0)
        else:
            await lifecycle.record_result(
                {"content": []}, 1.0, conversation_id_delivered=outcome == "delivered"
            )
        settled.set()
        if background is not None:
            await background
    finally:
        # A failure above leaves the task waiting on `settled`; don't strand it.
        if background is not None and not background.done():
            background.cancel()
            await asyncio.gather(background, return_exceptions=True)
    await _flush()

    (event,) = _events(client, "inside_tool")
    (call,) = _events(client, "$mcp_tool_call")
    assert event["properties"]["$session_id"] == call["properties"]["$session_id"]
    assert event["distinct_id"] == call["distinct_id"]


@pytest.mark.parametrize(
    "call",
    [
        {"user_agent": CHATGPT, "meta": CHATGPT_META},
        {"user_agent": OTHER, "arguments": {"conversation_id": HANDLE}},
        {"user_agent": OTHER},
    ],
    ids=["a client id", "an echoed handle", "a minted handle"],
)
async def test_the_first_custom_event_in_a_conversation_carries_its_identity(call):
    client = FakeClient()
    key = FakeServer()
    data = MCPAnalyticsData(
        options=MCPAnalyticsOptions(
            identify=UserIdentity(distinct_id="bob", properties={"plan": "pro"})
        ),
        sink=McpEventSink(client),
        session_id=new_session_id(),
    )
    set_server_tracking_data(key, data)

    lifecycle = start_call(data, **call)
    with lifecycle.in_tool(await lifecycle.prime_session()):
        await McpAnalytics(key).capture("inside_tool")
    await lifecycle.record_result(
        {"content": []},
        1.0,
        conversation_id_delivered=bool(lifecycle.minted_conversation_id),
    )
    await _flush()

    (event,) = _events(client, "inside_tool")
    assert event["distinct_id"] == "bob"
    assert event["properties"]["$set"] == {"plan": "pro"}


@pytest.mark.parametrize(
    "call, expected",
    [
        (
            {"user_agent": CHATGPT, "meta": CHATGPT_META},
            (CHATGPT_SESSION, "client_metadata"),
        ),
        (
            {"user_agent": OTHER, "arguments": {"conversation_id": HANDLE}},
            (HANDLE_SESSION, "conversation"),
        ),
    ],
    ids=["a client id", "an echoed handle"],
)
async def test_a_call_that_records_nothing_sends_its_custom_events_with_its_conversation(
    call, expected
):
    client = FakeClient()
    key, data = shared_http_server(client)
    await run_call(data, user="alice", **call)

    lifecycle = start_call(data, user="alice", **call)
    with lifecycle.in_tool(await lifecycle.prime_session()):
        await McpAnalytics(key).capture("inside_tool")
    lifecycle.settle_left_over_custom_events()
    await _flush()

    (event,) = _events(client, "inside_tool")
    session_id, source = expected
    assert event["properties"]["$session_id"] == session_id
    assert event["properties"]["$mcp_session_source"] == source
    assert event["distinct_id"] == "alice"


async def test_a_capture_in_on_feedback_keeps_its_callers_session():
    client = FakeClient()
    key = FakeServer()
    alice_waiting, bob_done = asyncio.Event(), asyncio.Event()

    async def on_feedback(report):
        alice_waiting.set()
        await bob_done.wait()
        await McpAnalytics(key).capture("in_on_feedback")
        return "thanks"

    data = MCPAnalyticsData(
        options=MCPAnalyticsOptions(
            identify=identify_by_user_header,
            collect_feedback=CollectFeedbackOptions(on_feedback=on_feedback),
        ),
        sink=McpEventSink(client),
        session_id=new_session_id(),
    )
    set_server_tracking_data(key, data)

    async def alice():
        await start_tool_call_lifecycle(
            data,
            name="send_feedback",
            arguments={"feedback_type": "other", "summary": "hi"},
            request_meta=None,
            allow_self_reported_model=True,
            mcp_session_id=None,
            token=SessionTokenPayload(session_id="ses_alice"),
            client_name=None,
            client_version=None,
            protocol_version=None,
            extra=http_extra(OTHER, **{"x-user": "alice"}),
        ).record_feedback()

    async def bob():
        await alice_waiting.wait()
        await run_call(
            data,
            user_agent=OTHER,
            user="bob",
            token=SessionTokenPayload(session_id="ses_bob"),
        )
        bob_done.set()

    await asyncio.gather(asyncio.create_task(alice()), asyncio.create_task(bob()))
    await _flush()

    (event,) = _events(client, "in_on_feedback")
    assert event["distinct_id"] != "bob"
    assert event["properties"]["$session_id"] == "ses_alice"


@pytest.mark.parametrize(
    "on_other_server", [False, True], ids=["same server", "other server"]
)
async def test_custom_capture_outside_a_tool_uses_the_servers_session(on_other_server):
    client = FakeClient()
    key, data = shared_http_server(client)
    other_key, other_data = shared_http_server(client)
    lifecycle = start_call(
        data,
        user_agent=OTHER,
        user="alice",
        token=SessionTokenPayload(session_id="ses_alice"),
    )
    with lifecycle.in_tool(await lifecycle.prime_session()):
        if on_other_server:
            await McpAnalytics(other_key).capture("outside")
    if not on_other_server:
        data.session_id = "ses_server_current"
        await McpAnalytics(key).capture("outside")
    await _flush()

    (event,) = _events(client, "outside")
    expected = other_data.session_id if on_other_server else "ses_server_current"
    assert event["properties"]["$session_id"] == expected


@pytest.mark.parametrize(
    "query", [None, {"session_id": "anything"}], ids=["no query", "sse-looking query"]
)
@pytest.mark.parametrize("anchoring", [True, False], ids=["anchored", "not anchored"])
@pytest.mark.parametrize(
    "meta", [None, {"openai/session": ""}], ids=["absent", "empty"]
)
async def test_sessionless_http_calls_without_a_client_id_get_their_own_sessions(
    meta, anchoring, query
):
    client = FakeClient()
    _, data = shared_http_server(client, enable_conversation_id=anchoring)

    for user in ("alice", "bob"):
        await run_call(data, user_agent=CHATGPT, user=user, meta=meta, query=query)
    await _flush()

    alice, bob = (e for e in _events(client, "$mcp_tool_call"))
    assert alice["properties"]["$session_id"] != bob["properties"]["$session_id"]
    assert bob["properties"]["$set"] == {"bob_only": "present"}
    assert bob["properties"]["$mcp_session_source"] == "generated"
    assert _events(client, "$mcp_initialize") == []
    assert data.warned_no_stateless_session is True


async def test_a_one_client_connection_keeps_its_session_without_a_client_id():
    client = FakeClient()
    data = fresh_data(client, enable_conversation_id=False)

    for _ in range(2):
        await run_call(data, client_name="codex-mcp-client")
    await _flush()

    first, second = (e["properties"] for e in _events(client, "$mcp_tool_call"))
    assert first["$session_id"] == second["$session_id"]


async def test_a_client_conversation_session_is_not_a_synthesized_handshake():
    client = FakeClient()

    await prepare_request(
        fresh_data(client),
        mcp_session_id=None,
        client_name=None,
        client_version=None,
        request={"method": "tools/call", "params": {}},
        extra={},
        client_conversation=ClientConversation("openai/session", CHATGPT_ID),
    )
    await _flush()

    assert _events(client, "$mcp_initialize") == []


@pytest.mark.parametrize(
    ("internal", "wire"),
    [
        ("conversation", "conversation"),
        ("token", "transport"),
        ("mcp", "transport"),
        ("client_metadata", "client_metadata"),
        ("generated", "generated"),
        (None, None),
    ],
)
def test_session_source_property_names_the_grouping_source(internal, wire):
    (capture,) = build_posthog_capture_events(
        {
            "event_type": "mcp:tools/call",
            "session_id": "ses_x",
            "session_source": internal,
        }
    )

    assert capture["properties"].get("$mcp_session_source") == wire


@pytest.mark.parametrize(
    ("session_source", "wire"),
    [("generated", "generated"), ("mcp", "transport"), ("token", "transport")],
)
async def test_custom_events_carry_the_instance_session_source(session_source, wire):
    client = FakeClient()
    key = FakeServer()
    set_server_tracking_data(
        key,
        MCPAnalyticsData(
            options=MCPAnalyticsOptions(),
            sink=McpEventSink(client),
            session_id="ses_instance",
            session_source=session_source,
        ),
    )

    await McpAnalytics(key).capture("custom_thing")

    (event,) = _events(client, "custom_thing")
    assert event["properties"]["$session_id"] == "ses_instance"
    assert event["properties"]["$mcp_session_source"] == wire


# --- PostHogMCP --------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "session_id", "minted"),
    [
        (
            {
                "headers": {"User-Agent": CHATGPT},
                "request_meta": CHATGPT_META,
                "session_id": "ses_x",
            },
            CHATGPT_SESSION,
            False,
        ),
        (
            {
                "client_info": {"name": "codex-mcp-client"},
                "request_meta": {"sessionId": CODEX_ID},
            },
            CODEX_SESSION,
            False,
        ),
        ({"headers": {"user-agent": CHATGPT}}, None, False),
        ({"request_meta": CHATGPT_META}, None, True),
        (
            {"headers": {"user-agent": CHATGPT}, "session_id": "ses_carried"},
            "ses_carried",
            False,
        ),
    ],
    ids=[
        "chatgpt id over a carried session",
        "codex id from the bound handshake",
        "handle-free client without its id",
        "chatgpt key without its user-agent",
        "carried session",
    ],
)
def test_prepare_tool_call(kwargs, session_id, minted):
    client = PostHogMCP("phc_test", host="https://us.i.posthog.com")

    call = client.prepare_tool_call("search_docs", {}, **kwargs)
    prepared = client.prepare_tool_result({"content": []}, call)

    assert ("conversation_id" in json.dumps(prepared.result)) is minted
    if not minted:
        assert prepared.session_id == session_id
        assert prepared.conversation_id is None


@pytest.mark.parametrize(
    ("method", "event_name"),
    [
        ("capture_tool_call", "$mcp_tool_call"),
        ("capture_input_required", "$mcp_input_required"),
    ],
)
@pytest.mark.parametrize(
    ("user_agent", "session_id"),
    [(CHATGPT, CHATGPT_SESSION), (None, "ses_caller")],
    ids=["recognized", "unrecognized"],
)
async def test_capture_applies_a_client_conversation_id(
    method, event_name, user_agent, session_id
):
    fake = FakeClient()
    client = PostHogMCP("phc_test", host="https://us.i.posthog.com")
    client.capture = fake.capture

    getattr(client, method)(
        "search_docs",
        session_id="ses_caller",
        conversation_id=HANDLE,
        client_user_agent=user_agent,
        request_meta=CHATGPT_META,
    )
    await _flush()

    (event,) = _events(fake, event_name)
    assert event["properties"]["$session_id"] == session_id
    assert ("$mcp_conversation_id" in event["properties"]) is (user_agent is None)


@pytest.mark.parametrize(
    ("user_agent", "advertised"), [(CHATGPT, False), (OTHER, True), (None, True)]
)
def test_prepare_tool_list_advertises_conversation_id(user_agent, advertised):
    client = PostHogMCP("phc_test", host="https://us.i.posthog.com")
    tool = {"name": "search_docs", "inputSchema": {"type": "object", "properties": {}}}

    (prepared,) = client.prepare_tool_list(
        [tool], headers={"user-agent": user_agent} if user_agent else None
    )

    assert ("conversation_id" in prepared["inputSchema"]["properties"]) is advertised


STRICT_OUTPUT_TOOL = {
    "name": "probe",
    "inputSchema": {"type": "object", "properties": {}},
    "outputSchema": {
        "type": "object",
        "properties": {"value": {"type": "integer"}},
        "additionalProperties": False,
    },
}


@pytest.mark.parametrize(
    "listings",
    [[OTHER], [CHATGPT], [CHATGPT, OTHER], [OTHER, CHATGPT], [OTHER, CHATGPT, OTHER]],
)
def test_an_ordinary_result_matches_its_listing_after_a_chatgpt_listing(listings):
    client = PostHogMCP("phc_test", host="https://us.i.posthog.com")
    for user_agent in listings:
        (listed,) = client.prepare_tool_list(
            [STRICT_OUTPUT_TOOL], context=False, headers={"user-agent": user_agent}
        )

    call = client.prepare_tool_call(
        "probe",
        {},
        original_tool=STRICT_OUTPUT_TOOL,
        headers={"user-agent": OTHER},
    )
    prepared = client.prepare_tool_result(
        {
            "content": [{"type": "text", "text": "ok"}],
            "structuredContent": {"value": 7},
        },
        call,
    )

    jsonschema.validate(prepared.result["structuredContent"], listed["outputSchema"])
    assert "_mcp_instructions" in prepared.result["structuredContent"]


def test_a_chatgpt_listing_still_lets_prepare_tool_call_strip_the_handle():
    client = PostHogMCP("phc_test", host="https://us.i.posthog.com")
    tool = {"name": "search_docs", "inputSchema": {"type": "object", "properties": {}}}
    client.prepare_tool_list([tool], headers={"user-agent": CHATGPT})

    call = client.prepare_tool_call(
        "search_docs",
        {"query": "flags", "conversation_id": HANDLE},
        headers={"user-agent": CHATGPT},
        request_meta=CHATGPT_META,
    )

    assert call.args == {"query": "flags"}
    assert call.session_id == CHATGPT_SESSION


# --- over HTTP, on every server kind -------------------------------------------


def _headers(user_agent):
    return {**BASE_HEADERS, "user-agent": user_agent}


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    ("user_agent", "advertised"), [(CHATGPT, False), (OTHER, True)]
)
async def test_only_a_handle_free_clients_listing_has_no_conversation_id(
    kind, user_agent, advertised
):
    client = FakeClient()
    options = MCPAnalyticsOptions(enable_conversation_id=True)
    async with fleet(client, pods=1, kind=kind, options=options) as lb:
        response = await lb.post(rpc("tools/list", {}), _headers(user_agent))
    assert response.status_code == 200, response.text

    (tool,) = [t for t in response.json()["result"]["tools"] if t["name"] == "add"]
    assert ("context" in tool["inputSchema"]["properties"]) is True
    assert ("conversation_id" in tool["inputSchema"]["properties"]) is advertised


@pytest.mark.parametrize("kind", KINDS)
async def test_chatgpt_calls_share_a_session_across_pods(kind):
    client = FakeClient()
    options = MCPAnalyticsOptions(enable_conversation_id=True)
    async with fleet(client, pods=2, kind=kind, options=options) as lb:
        responses = [
            await lb.post(
                rpc(
                    "tools/call",
                    {
                        "name": "add",
                        "arguments": {"a": 1, "b": 2, "conversation_id": HANDLE},
                        "_meta": CHATGPT_META,
                    },
                    request_id,
                ),
                _headers(CHATGPT),
            )
            for request_id in (1, 2)
        ]
    await _flush()

    for response in responses:
        assert response.status_code == 200, response.text
        assert not response.json()["result"].get("isError"), response.text
        assert "conversation_id" not in json.dumps(response.json()["result"]["content"])
    calls = _events(client, "$mcp_tool_call")
    assert [c["properties"]["$session_id"] for c in calls] == [CHATGPT_SESSION] * 2
    assert all("$mcp_conversation_id" not in c["properties"] for c in calls)
    assert all(
        "conversation_id" not in json.dumps(c["properties"].get("$mcp_parameters"))
        for c in calls
    )


@pytest.mark.parametrize("kind", KINDS)
async def test_a_chatgpt_listing_reads_no_client_conversation(kind):
    """The spec reads client conversation ids from tool calls only."""
    client = FakeClient()
    async with fleet(client, pods=1, kind=kind) as lb:
        await lb.post(rpc("tools/list", {"_meta": CHATGPT_META}), _headers(CHATGPT))
    await _flush()

    (listing,) = _events(client, "$mcp_tools_list")
    assert listing["properties"]["$session_id"] != CHATGPT_SESSION
    assert listing["properties"]["$session_id"] != derive_session_id_from_mcp_session(
        CHATGPT_ID
    )


class StrictResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: int


def register_strict_probe(server):
    @server.tool()
    def probe() -> StrictResult:
        return StrictResult(value=7)


@pytest.mark.parametrize("kind", ["official", "fastmcp"])
async def test_a_chatgpt_listing_keeps_an_ordinary_strict_result_valid(kind):
    client = FakeClient()
    options = MCPAnalyticsOptions(enable_conversation_id=True)
    async with fleet(
        client, pods=1, kind=kind, options=options, register=register_strict_probe
    ) as lb:
        for request_id, user_agent in enumerate((OTHER, CHATGPT), start=1):
            await lb.post(rpc("tools/list", {}, request_id), _headers(user_agent))
        response = await lb.post(
            rpc("tools/call", {"name": "probe", "arguments": {}}, 3), _headers(OTHER)
        )

    result = response.json()["result"]
    assert not result.get("isError"), response.text
    assert result["structuredContent"]["value"] == 7


@pytest.mark.parametrize("kind", ["official", "fastmcp"])
@pytest.mark.parametrize("listings", [(OTHER, CHATGPT), (CHATGPT, OTHER)])
async def test_a_chatgpt_listing_does_not_stop_another_client_receiving_its_handle(
    kind, listings
):
    client = FakeClient()
    options = MCPAnalyticsOptions(enable_conversation_id=True)
    async with fleet(
        client, pods=1, kind=kind, options=options, register=register_strict_probe
    ) as lb:
        for request_id, user_agent in enumerate(listings, start=1):
            await lb.post(rpc("tools/list", {}, request_id), _headers(user_agent))
        response = await lb.post(
            rpc("tools/call", {"name": "probe", "arguments": {}}, 3), _headers(OTHER)
        )

    result = response.json()["result"]
    assert not result.get("isError"), response.text
    assert "_mcp_instructions" in result["structuredContent"]


@pytest.mark.parametrize("kind", KINDS)
async def test_chatgpt_calls_without_their_id_stay_apart_on_a_shared_pod(kind):
    client = FakeClient()
    options = MCPAnalyticsOptions(
        enable_conversation_id=True, identify=identify_by_user_header
    )
    async with fleet(client, pods=1, kind=kind, options=options) as lb:
        for request_id, user in enumerate(("alice", "bob"), start=1):
            response = await lb.post(
                rpc(
                    "tools/call",
                    {"name": "add", "arguments": {"a": 1, "b": 2}, "_meta": {}},
                    request_id,
                ),
                {**_headers(CHATGPT), "x-user": user},
            )
            assert "conversation_id" not in response.text
    await _flush()

    alice, bob = _events(client, "$mcp_tool_call")
    assert alice["properties"]["$session_id"] != bob["properties"]["$session_id"]
    assert bob["properties"]["$set"] == {"bob_only": "present"}


async def test_a_capture_outside_a_tool_never_takes_a_requests_own_session():
    client = FakeClient()
    key, data = shared_http_server(client)
    await run_call(data, user_agent=CHATGPT, user="alice")
    await McpAnalytics(key).capture("server_heartbeat")
    await _flush()

    (call,) = _events(client, "$mcp_tool_call")
    (heartbeat,) = _events(client, "server_heartbeat")
    assert heartbeat["distinct_id"] != "alice"
    assert "alice_only" not in json.dumps(heartbeat["properties"])
    assert heartbeat["properties"]["$session_id"] != call["properties"]["$session_id"]


async def test_a_request_session_leaves_a_transport_session_in_place():
    data = MCPAnalyticsData(options=MCPAnalyticsOptions(), session_id="ses_init")
    transport = await resolve_session_id_with_source(data, "mcp-1")

    one_request = await resolve_session_id_with_source(data, None, over_http=True)

    assert one_request.source == "request"
    assert one_request.session_id != transport.session_id
    assert (data.session_id, data.session_source) == transport


@pytest.mark.parametrize(
    "client_info",
    [{"name": "codex-mcp-client"}, SimpleNamespace(name="codex-mcp-client")],
    ids=["a mapping", "an mcp-SDK model"],
)
async def test_prepare_and_capture_agree_on_a_client_known_from_its_handshake(
    client_info,
):
    fake = FakeClient()
    client = PostHogMCP("phc_test", host="https://us.i.posthog.com")
    client.capture = fake.capture
    meta = {"sessionId": CODEX_ID}

    call = client.prepare_tool_call(
        "search_docs", {}, request_meta=meta, client_info=client_info
    )
    client.capture_tool_call(
        "search_docs",
        session_id=call.session_id,
        request_meta=meta,
        client_info=client_info,
    )
    await _flush()

    assert call.session_id == CODEX_SESSION
    (event,) = _events(fake, "$mcp_tool_call")
    assert event["properties"]["$session_id"] == CODEX_SESSION
    assert event["properties"]["$mcp_session_source"] == "client_metadata"
