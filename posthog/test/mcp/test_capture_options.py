"""``capture_parameters``, ``capture_responses`` and ``capture_error_messages``.

A host whose tools carry data it must not send turns these off. An option that
is off skips the payload entirely: the SDK neither builds nor sanitizes it
(posthog-python#1346). A result is still measured, see test_response_size.py.
"""

import json
from types import SimpleNamespace

import pytest

from posthog.mcp import MCPAnalyticsOptions
from posthog.mcp._event_types import MCPAnalyticsEventType
from posthog.mcp._instrumentation import (
    record_resource_request,
    record_tool_call,
    record_tools_list,
    start_tool_call_lifecycle,
)
from posthog.mcp._internal import MCPAnalyticsData
from posthog.mcp._sink import McpEventSink
from posthog.mcp.constants import PostHogMCPAnalyticsProperty as P
from posthog.mcp.session import ResolvedSession
from posthog.test.mcp._helpers import FakeClient, events_named, flush_background
from posthog.test.mcp.test_initialize_handshake import (
    KINDS,
    call_add,
    fleet,
    handshake,
    list_tools,
)

SESSION = ResolvedSession("ses_test", "generated")
SECRET = "acme-prod"


class NotFound(Exception):
    pass


class CountingResult:
    """A tool result that counts how often it is serialized."""

    isError = False

    def __init__(self):
        self.dumps = 0

    def model_dump(self, **_kwargs):
        self.dumps += 1
        return {"content": [{"type": "text", "text": SECRET}]}


class CountingArguments(dict):
    """A nested argument value that counts how often it is walked."""

    reads = 0

    def items(self):
        self.reads += 1
        return super().items()

    def __iter__(self):
        self.reads += 1
        return super().__iter__()


def _data(**options):
    client = FakeClient()
    data = MCPAnalyticsData(
        options=MCPAnalyticsOptions(**options), sink=McpEventSink(client)
    )
    return data, client


async def _record_lookup(options, *, result=None, error=None, arguments=None):
    data, client = _data(**options)
    await record_tool_call(
        data,
        SESSION,
        name="lookup",
        arguments={"workspace": SECRET} if arguments is None else arguments,
        result=result,
        error=error,
        input_schema={"type": "object", "properties": {"workspace": {}}},
    )
    await flush_background()
    return client


def _tool_call(client):
    return events_named(client, "$mcp_tool_call")[0]["properties"]


@pytest.mark.parametrize(
    "options, sent, withheld",
    [
        ({}, {P.PARAMETERS, P.RESPONSE}, set()),
        ({"capture_parameters": False}, {P.RESPONSE}, {P.PARAMETERS}),
        ({"capture_responses": False}, {P.PARAMETERS}, {P.RESPONSE}),
        (
            {"capture_parameters": False, "capture_responses": False},
            set(),
            {P.PARAMETERS, P.RESPONSE},
        ),
    ],
)
async def test_payload_options_decide_which_payloads_a_tool_call_sends(
    options, sent, withheld
):
    client = await _record_lookup(
        options, result={"content": [{"type": "text", "text": "found"}]}
    )

    props = _tool_call(client)
    assert sent <= props.keys()
    assert not withheld & props.keys()
    assert props[P.INPUT_KEYS] == ["workspace"]


@pytest.mark.parametrize(
    "option, payload",
    [("capture_responses", "result"), ("capture_parameters", "arguments")],
)
@pytest.mark.parametrize("enabled", [True, False])
async def test_a_payload_is_only_read_when_its_option_is_on(option, payload, enabled):
    result = CountingResult()
    nested = CountingArguments(workspace=SECRET)

    await _record_lookup({option: enabled}, result=result, arguments={"filter": nested})

    reads = result.dumps if payload == "result" else nested.reads
    assert (reads > 0) is enabled


@pytest.mark.parametrize(
    "error, error_type",
    [
        (NotFound(f"workspace {SECRET} not found"), "NotFound"),
        (
            {"isError": True, "content": [{"type": "text", "text": SECRET}]},
            "Error",
        ),
    ],
)
@pytest.mark.parametrize("enabled", [True, False])
async def test_error_message_option_decides_whether_failure_text_is_sent(
    error, error_type, enabled
):
    is_result = isinstance(error, dict)
    client = await _record_lookup(
        {
            "capture_error_messages": enabled,
            "capture_parameters": False,
            "capture_responses": False,
        },
        result=error if is_result else None,
        error=None if is_result else error,
    )

    props = _tool_call(client)
    exception = events_named(client, "$exception")[0]["properties"]
    values = [entry["value"] for entry in exception["$exception_list"]]
    assert props[P.IS_ERROR] is True
    assert props[P.ERROR_TYPE] == error_type
    assert (SECRET in json.dumps(client.events)) is enabled
    if not enabled:
        assert props[P.ERROR_MESSAGE] == "Tool lookup returned an error"
        assert values == ["Tool lookup returned an error"]


async def test_error_message_option_off_keeps_the_type_behind_a_dispatch_wrapper():
    from posthog.test.mcp.test_error_properties import _sdk_tool_error

    try:
        try:
            raise NotFound(f"workspace {SECRET} not found")
        except NotFound as cause:
            raise _sdk_tool_error()(
                f"Error executing tool lookup: workspace {SECRET} not found"
            ) from cause
    except Exception as wrapped:  # noqa: BLE001
        error = wrapped

    client = await _record_lookup({"capture_error_messages": False}, error=error)

    assert _tool_call(client)[P.ERROR_TYPE] == "NotFound"
    exception = events_named(client, "$exception")[0]["properties"]
    assert {entry["value"] for entry in exception["$exception_list"]} == {
        "Tool lookup returned an error"
    }


ELICITATION = {
    "method": "elicitation/create",
    "params": {
        "mode": "form",
        "message": f"Confirm deleting {SECRET}",
        "requestedSchema": {"type": "object", "properties": {"ok": {}}},
    },
}


class CountingRequest:
    """An input request model that counts how often it is serialized."""

    method = "elicitation/create"
    params = SimpleNamespace(mode="form")

    def __init__(self):
        self.dumps = 0

    def model_dump(self, **_kwargs):
        self.dumps += 1
        return ELICITATION


async def _record_round(options, requests, arguments=None):
    data, client = _data(**options)
    call = start_tool_call_lifecycle(
        data,
        name="connect",
        arguments=arguments or {},
        request_meta=None,
        allow_self_reported_model=False,
        mcp_session_id="transport-session",
        token=None,
        client_name=None,
        client_version=None,
        protocol_version="2026-07-28",
        extra={},
    )
    await call.record_result(
        {"resultType": "input_required", "inputRequests": requests},
        1.0,
        conversation_id_delivered=False,
    )
    await flush_background()
    return events_named(client, "$mcp_input_required")[0]["properties"]


@pytest.mark.parametrize(
    "options, sent",
    [
        ({}, {"auth": ELICITATION, "roots": {"method": "roots/list"}}),
        (
            {"capture_responses": False},
            {
                "auth": {"method": "elicitation/create", "params": {"mode": "form"}},
                "roots": {"method": "roots/list"},
            },
        ),
    ],
)
async def test_response_option_decides_how_much_of_an_input_round_is_sent(
    options, sent
):
    props = await _record_round(
        options, {"auth": ELICITATION, "roots": {"method": "roots/list", "params": {}}}
    )

    assert props[P.INPUT_REQUESTS] == sent
    assert props[P.INPUT_REQUEST_METHODS] == ["elicitation/create", "roots/list"]


@pytest.mark.parametrize("enabled", [True, False])
async def test_an_input_request_is_only_serialized_when_responses_are_captured(
    enabled,
):
    request = CountingRequest()

    props = await _record_round({"capture_responses": enabled}, {"auth": request})

    assert (request.dumps > 0) is enabled
    assert props[P.INPUT_REQUESTS]["auth"]["params"]["mode"] == "form"


class CountingErrorResult:
    """A failed tool result that counts how often its content is read."""

    isError = True

    def __init__(self):
        self.content_reads = 0

    @property
    def content(self):
        self.content_reads += 1
        return [{"type": "text", "text": SECRET}]


@pytest.mark.parametrize("enabled", [True, False])
async def test_a_failed_result_is_only_read_when_its_text_is_captured(enabled):
    result = CountingErrorResult()

    client = await _record_lookup(
        {"capture_error_messages": enabled, "capture_responses": False}, result=result
    )

    assert (result.content_reads > 0) is enabled
    assert _tool_call(client)[P.ERROR_TYPE] == "Error"


@pytest.mark.parametrize("name", ["Get_Organization_Memberships", "a" * 300])
async def test_withheld_error_text_names_the_tool_as_the_event_does(name):
    data, client = _data(capture_error_messages=False)
    await record_tool_call(
        data, SESSION, name=name, arguments={}, error=NotFound(SECRET)
    )
    await flush_background()

    props = _tool_call(client)
    exception = events_named(client, "$exception")[0]["properties"]
    assert props[P.TOOL_NAME][:28] == name[:28]
    assert props[P.ERROR_MESSAGE] == f"Tool {props[P.TOOL_NAME]} returned an error"
    assert exception["$exception_list"][0]["value"] == props[P.ERROR_MESSAGE]


async def test_a_long_error_type_is_the_same_with_and_without_its_text():
    long_type = type("Unavailable" * 30, (Exception,), {})

    types = [
        _tool_call(
            await _record_lookup(
                {"capture_error_messages": enabled}, error=long_type(SECRET)
            )
        )[P.ERROR_TYPE]
        for enabled in (True, False)
    ]

    assert types[0] == types[1]


def _wide_tree(depth):
    if depth == 0:
        return "y" * 200
    return {str(i): _wide_tree(depth - 1) for i in range(12)}


async def test_withheld_error_text_survives_a_payload_that_truncation_flattens():
    data, client = _data(capture_error_messages=False)
    await record_tool_call(
        data,
        SESSION,
        name="lookup",
        arguments={},
        result=_wide_tree(4),
        error=FileNotFoundError(2, SECRET),
    )
    await flush_background()

    exception = events_named(client, "$exception")[0]["properties"]
    assert _tool_call(client)[P.ERROR_MESSAGE] == "Tool lookup returned an error"
    assert SECRET not in json.dumps(client.events)
    assert exception["$exception_list"][0]["value"] == "Tool lookup returned an error"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("enabled", [True, False])
async def test_payload_options_cover_every_event_of_an_instrumented_server(
    kind, enabled
):
    client = FakeClient()
    options = MCPAnalyticsOptions(
        enable_conversation_id=False,
        capture_parameters=enabled,
        capture_responses=enabled,
    )
    async with fleet(client, kind=kind, options=options) as lb:
        headers, _ = await handshake(lb)
        await list_tools(lb, headers)
        await call_add(lb, headers)
    await flush_background()

    sent = {e["event"]: e["properties"] for e in client.events}
    assert {"$mcp_initialize", "$mcp_tools_list", "$mcp_tool_call"} <= sent.keys()
    assert [P.PARAMETERS in props for props in sent.values()] == [enabled] * len(sent)
    assert (P.RESPONSE in sent["$mcp_tool_call"]) is enabled
    assert sent["$mcp_tool_call"]["$mcp_intent"] == "adding"
    assert sent["$mcp_initialize"]["$mcp_client_name"] == "codex-mcp-client"


@pytest.mark.parametrize("enabled", [True, False])
async def test_parameter_option_covers_rounds_and_resource_reads(enabled):
    data, client = _data(capture_parameters=enabled)
    await record_resource_request(
        data,
        SESSION,
        event_type=MCPAnalyticsEventType.MCP_RESOURCES_READ,
        request={"method": "resources/read", "params": {"uri": "file:///a"}},
    )
    await flush_background()
    round_props = await _record_round(
        {"capture_parameters": enabled}, {}, arguments={"workspace": SECRET}
    )

    assert (P.PARAMETERS in client.events[0]["properties"]) is enabled
    assert (P.PARAMETERS in round_props) is enabled


@pytest.mark.parametrize(
    "enabled, messages",
    [
        (True, [f"tenant {SECRET} failed"] * 2),
        (False, ["tools/list returned an error", "resources/read returned an error"]),
    ],
)
async def test_error_message_option_covers_failed_listings_and_reads(enabled, messages):
    data, client = _data(capture_error_messages=enabled)
    error = RuntimeError(f"tenant {SECRET} failed")
    await record_tools_list(
        data,
        SESSION,
        names=[],
        request={"method": "tools/list"},
        is_error=True,
        error=error,
    )
    await record_resource_request(
        data,
        SESSION,
        event_type=MCPAnalyticsEventType.MCP_RESOURCES_READ,
        request={"method": "resources/read", "params": {"uri": "file:///a"}},
        error=error,
    )
    await flush_background()

    failed = [e for e in client.events if e["event"] != "$exception"]
    exceptions = events_named(client, "$exception")
    assert [e["properties"][P.ERROR_MESSAGE] for e in failed] == messages
    assert [
        e["properties"]["$exception_list"][0]["value"] for e in exceptions
    ] == messages
