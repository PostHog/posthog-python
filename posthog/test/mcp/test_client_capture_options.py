"""``PostHogMCP(capture_error_messages=...)``: the manual client's counterpart
of the `instrument()` option, in test_capture_options.py."""

import pytest

from posthog.mcp import PostHogMCP
from posthog.mcp.constants import PostHogMCPAnalyticsProperty as P
from posthog.test.mcp._helpers import events_named, flush_background

SECRET = "workspace-4242-secret"


class Failure(Exception):
    status_code = 503


def _raised():
    try:
        raise Failure(f"{SECRET} not found")
    except Failure as error:
        return error


def _capture_tool_call(client, error):
    client.capture_tool_call("lookup", is_error=True, error=error)


def _capture_tools_list(client, error):
    client.capture_tools_list(is_error=True, error=error)


@pytest.mark.parametrize(
    "capture, event_name, placeholder, status",
    [
        (_capture_tool_call, "$mcp_tool_call", "Tool lookup returned an error", 503),
        (_capture_tools_list, "$mcp_tools_list", "tools/list returned an error", None),
    ],
)
@pytest.mark.parametrize("enabled", [True, False])
async def test_error_message_option_decides_whether_failure_text_is_sent(
    capture, event_name, placeholder, status, enabled
):
    events = []
    client = PostHogMCP(
        "phc_test",
        send=False,
        before_send=lambda event: events.append(event) or event,
        capture_error_messages=enabled,
    )
    capture(client, _raised())
    await flush_background()

    props = events_named(events, event_name)[0]["properties"]
    exception = events_named(events, "$exception")[0]["properties"]["$exception_list"][
        0
    ]
    assert (SECRET in str(events)) is enabled
    assert props[P.ERROR_TYPE] == "Failure"
    assert props.get(P.ERROR_STATUS) == status
    assert exception["type"] == "Failure"
    assert exception["stacktrace"]["frames"]
    if not enabled:
        assert props[P.ERROR_MESSAGE] == placeholder
        assert exception["value"] == placeholder


@pytest.mark.parametrize("enabled", [True, False])
async def test_tools_list_failure_without_error_uses_one_message(enabled):
    events = []
    client = PostHogMCP(
        "phc_test",
        send=False,
        before_send=lambda event: events.append(event) or event,
        capture_error_messages=enabled,
    )
    client.capture_tools_list(is_error=True)
    await flush_background()

    exception = events_named(events, "$exception")[0]["properties"]["$exception_list"][
        0
    ]
    assert exception["value"] == "tools/list returned an error"


@pytest.mark.parametrize(
    "errno, kept", [(2, True), (SECRET, False)], ids=["numeric", "text"]
)
async def test_errno_text_is_withheld_with_error_messages(errno, kept):
    events = []
    client = PostHogMCP(
        "phc_test",
        send=False,
        before_send=lambda event: events.append(event) or event,
        capture_error_messages=False,
    )
    try:
        raise OSError(errno, "failed")
    except OSError as error:
        client.capture_tool_call("lookup", is_error=True, error=error)
    await flush_background()

    exception = events_named(events, "$exception")[0]["properties"]["$exception_list"][
        0
    ]
    assert ("errno" in exception["mechanism"]["meta"]) is kept
    assert SECRET not in str(events)
