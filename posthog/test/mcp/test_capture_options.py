"""``capture_parameters``, ``capture_responses`` and ``capture_error_messages``.

A host whose tools carry data it must not send turns these off. An option that
is off skips the payload entirely: the SDK neither serializes nor sanitizes it,
so a large result costs the call nothing (posthog-python#1346).
"""

import json

import pytest

from posthog.mcp._input_required import normalize_input_requests
from posthog.mcp._instrumentation import (
    record_input_required,
    record_resource_request,
    record_tool_call,
    record_tools_list,
)
from posthog.mcp._event_types import MCPAnalyticsEventType
from posthog.mcp._internal import MCPAnalyticsData
from posthog.mcp._sink import McpEventSink
from posthog.mcp.constants import PostHogMCPAnalyticsProperty as P
from posthog.mcp.session import ResolvedSession
from posthog.mcp.types import MCPAnalyticsOptions
from posthog.test.mcp._helpers import FakeClient, events_named, flush_background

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


@pytest.mark.parametrize(
    "options, requests",
    [
        (
            {},
            {"auth": ELICITATION, "roots": {"method": "roots/list"}},
        ),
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
    options, requests
):
    data, client = _data(**options)
    await record_input_required(
        data,
        SESSION,
        conversation_id=None,
        name="connect",
        arguments={},
        requests=normalize_input_requests(
            {"auth": ELICITATION, "roots": {"method": "roots/list", "params": {}}}
        ),
        responses=None,
        allow_self_reported_model=False,
        analytics_owned_parameters=None,
        duration_ms=1.0,
        client_name=None,
        client_version=None,
        protocol_version=None,
        extra=None,
    )
    await flush_background()

    props = events_named(client, "$mcp_input_required")[0]["properties"]
    assert props[P.INPUT_REQUESTS] == requests
    assert props[P.INPUT_REQUEST_METHODS] == ["elicitation/create", "roots/list"]


@pytest.mark.parametrize("enabled", [True, False])
async def test_parameter_option_covers_every_automatic_event(enabled):
    data, client = _data(capture_parameters=enabled)
    await record_input_required(
        data,
        SESSION,
        conversation_id=None,
        name="connect",
        arguments={"workspace": SECRET},
        requests={},
        responses=None,
        allow_self_reported_model=False,
        analytics_owned_parameters=None,
        duration_ms=1.0,
        client_name=None,
        client_version=None,
        protocol_version=None,
        extra=None,
    )
    await record_tools_list(data, SESSION, names=[], request={"method": "tools/list"})
    await record_resource_request(
        data,
        SESSION,
        event_type=MCPAnalyticsEventType.MCP_RESOURCES_READ,
        request={"method": "resources/read", "params": {"uri": "file:///a"}},
    )
    await flush_background()

    assert len(client.events) == 3
    assert [P.PARAMETERS in e["properties"] for e in client.events] == [enabled] * 3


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
