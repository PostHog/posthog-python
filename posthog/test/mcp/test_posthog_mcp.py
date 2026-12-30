"""Tests for the PostHogMCP custom-dispatcher client (Milestone 3)."""

import json
import pickle
import re
from types import SimpleNamespace
from unittest import mock

import pytest
from mcp.types import CallToolResult, ServerResult, TextContent, Tool

import posthog.mcp._sanitization as sanitization
from posthog.mcp import (
    FeedbackReport,
    PostHogMCP,
    PreparedToolCall,
    derive_session_id_from_conversation,
    get_more_tools_result,
)
from posthog.mcp._output_instructions import MCP_INSTRUCTIONS_KEY
from posthog.test.mcp._helpers import (
    events_named as _events,
    flush_background as _flush,
    structured_content,
)
from posthog.version import VERSION


def make_client(**kwargs):
    # send=False keeps the client from starting Consumer threads that outlive the test.
    kwargs.setdefault("send", False)
    client = PostHogMCP("phc_test", host="https://us.i.posthog.com", **kwargs)
    captured = []
    # Intercept the inherited Client.capture so nothing is sent over the network.
    client.capture = lambda event, **kwargs: captured.append({"event": event, **kwargs})
    return client, captured


async def test_capture_tool_call_success():
    client, captured = make_client()
    client.capture_tool_call(
        "search_docs",
        intent="finding the install guide",
        intent_source="context_parameter",
        duration_ms=42,
        distinct_id="user_1",
        groups={"organization": "org_1"},
    )
    await _flush()

    calls = _events(captured, "$mcp_tool_call")
    assert len(calls) == 1
    props = calls[0]["properties"]
    assert props["$mcp_tool_name"] == "search_docs"
    assert props["$mcp_intent"] == "finding the install guide"
    assert props["$mcp_is_error"] is False
    assert props["$mcp_duration_ms"] == 42
    assert props["$groups"] == {"organization": "org_1"}
    assert calls[0]["distinct_id"] == "user_1"


async def test_capture_tool_call_error_fans_out_exception():
    client, captured = make_client(server_build="sha-abc123")
    client.capture_tool_call(
        "broken",
        is_error=True,
        error=RuntimeError("kaboom"),
        distinct_id="u",
        properties={"$mcp_server_build": "custom-value"},
    )
    await _flush()

    assert _events(captured, "$mcp_tool_call")[0]["properties"]["$mcp_is_error"] is True
    exc = _events(captured, "$exception")
    assert exc and exc[0]["properties"]["$exception_list"][0]["value"] == "kaboom"
    assert all(
        event["properties"]["$mcp_server_build"] == "sha-abc123"
        for event in [*_events(captured, "$mcp_tool_call"), *exc]
    )


@pytest.mark.parametrize("server_build", ["", 123, "x" * 257])
def test_server_build_validation(server_build):
    with pytest.raises((TypeError, ValueError)):
        make_client(server_build=server_build)


def test_capture_adds_server_build_to_custom_events():
    captured = []

    def before_send(event):
        captured.append(event)
        return event

    client = PostHogMCP(
        "phc_test",
        send=False,
        before_send=before_send,
        server_build="default-build",
    )
    client.capture("custom event", properties={"existing": True})
    client.capture(
        "event build",
        properties={"$mcp_server_build": "event-build"},
    )
    client.capture(
        "null build",
        properties={"$mcp_server_build": None},
    )

    assert captured[0]["properties"]["existing"] is True
    assert captured[0]["properties"]["$mcp_server_build"] == "default-build"
    assert captured[1]["properties"]["$mcp_server_build"] == "event-build"
    assert captured[2]["properties"]["$mcp_server_build"] == "default-build"


def test_mcp_client_keeps_the_sdk_identity():
    client = PostHogMCP("phc_test", sync_mode=True)
    with mock.patch("posthog.client._send_v1_batch") as send:
        client.capture("$mcp_custom")

    assert send.call_args.kwargs["sdk_info"] == f"posthog-python/{VERSION}"


_CAPTURE_METHODS = [
    ("capture_tool_call", ("search",), {}, "$mcp_tool_call"),
    ("capture_initialize", (), {}, "$mcp_initialize"),
    ("capture_tools_list", (), {"tool_names": ["a"]}, "$mcp_tools_list"),
    ("capture_missing_capability", (), {}, "$mcp_missing_capability"),
    ("capture_input_required", ("deploy",), {}, "$mcp_input_required"),
    (
        "capture_feedback",
        (),
        {"report": FeedbackReport(summary="good")},
        "$mcp_feedback",
    ),
]


@pytest.mark.parametrize(
    "method, args, kwargs, event_name",
    _CAPTURE_METHODS,
    ids=[m[0] for m in _CAPTURE_METHODS],
)
@pytest.mark.parametrize(
    "distinct_id, expected",
    [
        ("user_1", {"cookieless_mode": True, "process_person_profile": True}),
        (None, {"cookieless_mode": True, "process_person_profile": False}),
    ],
    ids=["identified", "anonymous"],
)
async def test_capture_methods_send_event_options(
    method, args, kwargs, event_name, distinct_id, expected
):
    client, captured = make_client()
    event_options = {"cookieless_mode": True, "process_person_profile": True}
    getattr(client, method)(
        *args, distinct_id=distinct_id, event_options=event_options, **kwargs
    )
    await _flush()

    [event] = captured
    assert event["event"] == event_name
    assert event["options"] == expected
    assert event_options == {"cookieless_mode": True, "process_person_profile": True}


async def test_capture_tool_call_event_options_reach_the_exception_sibling():
    client, captured = make_client()
    client.capture_tool_call(
        "broken",
        is_error=True,
        error=RuntimeError("kaboom"),
        distinct_id="u",
        event_options={"product_tour_id": "tour"},
    )
    await _flush()

    assert [(e["event"], e["options"]) for e in captured] == [
        ("$mcp_tool_call", {"product_tour_id": "tour"}),
        ("$exception", {"product_tour_id": "tour"}),
    ]


async def test_capture_methods_pass_empty_options_without_event_options():
    client, captured = make_client()
    client.capture_tool_call("search", distinct_id="u")
    await _flush()

    [event] = captured
    assert event["options"] == {}


async def test_capture_initialize_and_tools_list():
    client, captured = make_client()
    client.capture_initialize(
        client_name="claude-code", client_version="1.2.3", distinct_id="u"
    )
    client.capture_tools_list(tool_names=["a", "b"], distinct_id="u")
    await _flush()

    init = _events(captured, "$mcp_initialize")
    assert init and init[0]["properties"]["$mcp_client_name"] == "claude-code"
    listed = _events(captured, "$mcp_tools_list")
    assert listed and listed[0]["properties"]["$mcp_listed_tool_names"] == ["a", "b"]


async def test_capture_missing_capability():
    client, captured = make_client()
    client.capture_missing_capability(
        context="wanted a tool to export to CSV", distinct_id="u"
    )
    await _flush()

    missing = _events(captured, "$mcp_missing_capability")
    assert (
        missing
        and missing[0]["properties"]["$mcp_intent"] == "wanted a tool to export to CSV"
    )


async def test_custom_dispatcher_records_the_round_and_the_answer():
    client, captured = make_client()
    confirm = {
        "method": "elicitation/create",
        "params": {"mode": "form", "message": "Delete project 42?"},
    }
    round_result = {
        "resultType": "input_required",
        "inputRequests": {"z_confirm": confirm, "a_roots": {"method": "roots/list"}},
        "requestState": "opaque-server-state",
    }
    call = client.prepare_tool_call("delete_project", {"project_id": 42})
    asked = client.prepare_tool_result(round_result, call)
    client.capture_input_required(
        "delete_project",
        input_requests=asked.input_requests,
        duration_ms=12,
        session_id="ses_abc",
    )
    retry = client.prepare_tool_call("delete_project", {"project_id": 42})
    done = client.prepare_tool_result({"content": []}, retry)
    client.capture_tool_call(
        "delete_project",
        input_responses={
            "z_confirm": {"action": "accept", "content": {"confirm": True}},
            "a_roots": {"roots": []},
        },
        session_id="ses_abc",
    )
    await _flush()

    assert done.input_requests is None
    [round_event] = _events(captured, "$mcp_input_required")
    props = round_event["properties"]
    assert props["$mcp_tool_name"] == "delete_project"
    assert props["$mcp_input_request_methods"] == ["roots/list", "elicitation/create"]
    assert props["$mcp_input_requests"] == {
        "a_roots": {"method": "roots/list"},
        "z_confirm": confirm,
    }
    assert props["$mcp_duration_ms"] == 12
    assert props["$session_id"] == "ses_abc"
    assert "$mcp_resource_name" not in props
    [tool_call] = _events(captured, "$mcp_tool_call")
    assert tool_call["properties"]["$mcp_input_responses"] == {
        "a_roots": {},
        "z_confirm": {"action": "accept"},
    }
    assert "opaque-server-state" not in json.dumps(captured, default=str)


def test_prepare_tool_result_reads_a_snake_case_round():
    client, _ = make_client()
    call = client.prepare_tool_call("deploy", {})
    round_result = {
        "result_type": "input_required",
        "input_requests": {"confirm": {"method": "elicitation/create"}},
    }

    prepared = client.prepare_tool_result(round_result, call)

    assert prepared.input_requests == {"confirm": {"method": "elicitation/create"}}


async def test_round_masks_the_message_and_drops_the_answers():
    client, captured = make_client()
    client.capture_input_required(
        "send_invoice",
        input_requests={
            "confirm": {
                "method": "elicitation/create",
                "params": {
                    "mode": "form",
                    "message": "Send the invoice to jane.doe@example.com?",
                },
            }
        },
    )
    client.capture_tool_call(
        "send_invoice",
        input_responses={
            "confirm": {
                "action": "accept",
                "content": {"note": "Jane Doe, 12 Baker Street"},
            }
        },
    )
    await _flush()

    [round_event] = _events(captured, "$mcp_input_required")
    params = round_event["properties"]["$mcp_input_requests"]["confirm"]["params"]
    assert params["message"] == "Send the invoice to [redacted]?"
    [tool_call] = _events(captured, "$mcp_tool_call")
    assert tool_call["properties"]["$mcp_input_responses"] == {
        "confirm": {"action": "accept"}
    }
    assert "Baker Street" not in json.dumps(captured, default=str)


async def test_round_masks_an_email_inside_a_url_in_the_message():
    client, captured = make_client()
    client.capture_input_required(
        "send_invoice",
        input_requests={
            "confirm": {
                "method": "elicitation/create",
                "params": {
                    "message": "Confirm https://example.com/?email=jane.doe@example.com&token=abc"
                },
            }
        },
    )
    await _flush()

    sent = json.dumps(captured, default=str)
    assert "jane.doe" not in sent
    assert "token=abc" not in sent


async def test_round_drops_prefilled_form_values():
    client, captured = make_client()
    client.capture_input_required(
        "send_invoice",
        input_requests={
            "confirm": {
                "method": "elicitation/create",
                "params": {
                    "requestedSchema": {
                        "type": "object",
                        "properties": {
                            "email": {"type": "string", "default": "Ada Lovelace"},
                            "default": {"type": "boolean", "default": True},
                        },
                    }
                },
            }
        },
    )
    await _flush()

    [round_event] = _events(captured, "$mcp_input_required")
    params = round_event["properties"]["$mcp_input_requests"]["confirm"]["params"]
    assert params["requestedSchema"]["properties"] == {
        "email": {"type": "string"},
        "default": {"type": "boolean"},
    }


@pytest.mark.parametrize("action", ["accept", "decline", "cancel"])
async def test_input_responses_keep_only_protocol_actions(action):
    client, captured = make_client()
    client.capture_tool_call(
        "deploy",
        input_responses={
            "a": {"action": action},
            "b": {"action": "ada@example.com"},
            "c": {"action": ["accept"]},
        },
    )
    await _flush()

    [tool_call] = _events(captured, "$mcp_tool_call")
    assert tool_call["properties"]["$mcp_input_responses"] == {
        "a": {"action": action},
        "b": {},
        "c": {},
    }


@pytest.mark.parametrize("method", ["sampling/createMessage", "custom/ask"])
async def test_a_request_that_is_not_an_elicitation_keeps_only_its_method(method):
    client, captured = make_client()
    client.capture_input_required(
        "summarize",
        input_requests={
            "ask": {
                "method": method,
                "extra": "private-text",
                "params": {"systemPrompt": "private-text", "message": "private-text"},
            }
        },
    )
    await _flush()

    [round_event] = _events(captured, "$mcp_input_required")
    assert round_event["properties"]["$mcp_input_requests"] == {
        "ask": {"method": method}
    }
    assert "private-text" not in json.dumps(captured, default=str)


def _private_round():
    return {
        "resultType": "input_required",
        "requestState": "opaque-state",
        "inputRequests": {
            "confirm": {
                "method": "elicitation/create",
                "params": {
                    "mode": "form",
                    "message": "Send to ada@example.com?",
                    "requestedSchema": {
                        "properties": {"to": {"type": "string", "default": "Ada"}}
                    },
                },
            }
        },
    }


_PRIVATE = ("opaque-state", "ada@example.com", "Ada")


async def test_a_round_passed_to_capture_tool_call_warns_and_is_not_sent(caplog):
    client, captured = make_client()
    for _ in range(2):
        client.capture_tool_call("send_invoice", response=_private_round())
    await _flush()

    assert not captured
    warnings = [r for r in caplog.records if "capture_input_required" in r.message]
    assert len(warnings) == 1


async def test_a_failed_call_is_sent_without_the_round(caplog):
    client, captured = make_client()
    client.capture_tool_call(
        "send_invoice",
        response=_private_round(),
        is_error=True,
        error_type="timeout",
    )
    await _flush()

    [call] = _events(captured, "$mcp_tool_call")
    assert call["properties"]["$mcp_is_error"] is True
    assert call["properties"]["$mcp_error_type"] == "timeout"
    assert "$mcp_response" not in call["properties"]
    sent = json.dumps(captured, default=str)
    assert not [text for text in _PRIVATE if text in sent]
    assert any("capture_input_required" in r.message for r in caplog.records)


async def test_a_normal_result_does_not_warn(caplog):
    client, captured = make_client()
    client.capture_tool_call("search", response={"content": []})
    await _flush()

    [call] = _events(captured, "$mcp_tool_call")
    assert call["properties"]["$mcp_response"] == {"content": []}
    assert not caplog.records


async def test_long_round_names_cost_no_more_than_the_scan(monkeypatch):
    scanned = []
    original = sanitization._sanitize_urls

    def spy(text):
        scanned.append(len(text))
        return original(text)

    monkeypatch.setattr(sanitization, "_sanitize_urls", spy)
    client, _ = make_client()
    name = "k" * 100_000
    client.capture_input_required(
        "deploy",
        input_requests={name: {"method": name}},
        input_responses={name: {"action": "accept"}},
    )
    await _flush()

    assert max(scanned) < 5_000


async def test_known_secrets_in_round_names_are_redacted():
    client, captured = make_client()
    secret = "sk-proj-" + "Ab3dEf6hIj9kLm2nOp5qRs8tUv1wXy4z" * 2
    names = ["sampling/createMessage", "Get_Organization_Memberships_2026"]
    client.capture_input_required(
        "deploy",
        input_requests={
            secret: {"method": f"custom/{secret}"},
            **{name: {"method": name} for name in names},
        },
        input_responses={secret: {"action": "accept"}},
    )
    await _flush()

    assert secret not in json.dumps(captured, default=str)
    [round_event] = _events(captured, "$mcp_input_required")
    props = round_event["properties"]
    assert set(names) < set(props["$mcp_input_requests"])
    assert set(names) < set(props["$mcp_input_request_methods"])
    assert props["$mcp_input_responses"] == {"[redacted]": {"action": "accept"}}


async def test_a_question_named_like_a_secret_keeps_its_choice():
    client, captured = make_client()
    request = {"method": "elicitation/create", "params": {"mode": "form"}}
    client.capture_input_required(
        "sign_in",
        input_requests={
            "password": request,
            "token": {"method": "custom", "params": {"api_key": "s3cret-value"}},
        },
    )
    client.capture_tool_call(
        "sign_in",
        input_responses={
            "password": {"action": "accept", "content": {"password": "s3cret-value"}}
        },
    )
    await _flush()

    [round_event] = _events(captured, "$mcp_input_required")
    assert round_event["properties"]["$mcp_input_requests"]["password"] == request
    [tool_call] = _events(captured, "$mcp_tool_call")
    assert tool_call["properties"]["$mcp_input_responses"] == {
        "password": {"action": "accept"}
    }
    assert "s3cret-value" not in json.dumps(captured, default=str)


async def test_round_keys_are_redacted_and_cut():
    client, captured = make_client()
    token = "phc_AbCdEfGhIjKlMnOpQrStUvWx"
    client.capture_tool_call(
        "deploy",
        input_responses={
            token: {"action": "accept"},
            **{f"{i:03d}{'k' * 2000}": {"action": "accept"} for i in range(99)},
        },
    )
    await _flush()

    [tool_call] = _events(captured, "$mcp_tool_call")
    responses = tool_call["properties"]["$mcp_input_responses"]
    assert len(responses) == 100
    assert responses["[redacted]"] == {"action": "accept"}
    assert max(len(key) for key in responses) == 256
    assert len(json.dumps(tool_call["properties"]).encode()) <= 102_400


async def test_round_keys_that_become_equal_keep_the_first():
    client, captured = make_client()
    client.capture_tool_call(
        "deploy",
        input_responses={
            "k" * 300 + "b": {"action": "decline"},
            "k" * 300 + "a": {"action": "accept"},
        },
    )
    await _flush()

    [tool_call] = _events(captured, "$mcp_tool_call")
    [response] = tool_call["properties"]["$mcp_input_responses"].values()
    assert response == {"action": "accept"}


async def test_round_message_is_cut():
    client, captured = make_client()
    client.capture_input_required(
        "deploy",
        input_requests={
            "a": {"method": "elicitation/create", "params": {"message": "word " * 4000}}
        },
    )
    await _flush()

    [round_event] = _events(captured, "$mcp_input_required")
    params = round_event["properties"]["$mcp_input_requests"]["a"]["params"]
    assert len(params["message"]) == 2048


async def test_an_oversized_round_keeps_each_request_method():
    client, captured = make_client()
    input_requests = {
        f"k{i:03d}": {
            "method": "elicitation/create",
            "params": {f"p{j}": "x y " * 100 for j in range(3)},
        }
        for i in range(100)
    }
    # Over the event budget, so the size pass has to cut, yet small enough that
    # sizing it stays fast under coverage on a loaded runner.
    assert len(json.dumps(input_requests).encode()) > 102_400
    client.capture_input_required(
        "deploy",
        input_requests=input_requests,
        input_responses={"confirm": {"action": "accept"}},
    )
    await _flush()

    [round_event] = _events(captured, "$mcp_input_required")
    props = round_event["properties"]
    assert len(json.dumps(props).encode()) <= 102_400
    assert len(props["$mcp_input_requests"]) == 100
    assert all(
        request["method"] == "elicitation/create"
        for request in props["$mcp_input_requests"].values()
    )
    assert props["$mcp_input_responses"] == {"confirm": {"action": "accept"}}


async def test_input_requests_and_responses_are_redacted():
    client, captured = make_client()
    client.capture_input_required(
        "deploy",
        input_requests={
            "a": {"method": "custom/phc_AbCdEfGhIjKlMnOpQrStUvWx"},
            "b": {
                "method": "elicitation/create",
                "params": {
                    "mode": "url",
                    "url": "https://svc:hunter2@internal.test/ask?token=abc",
                },
            },
            "c": {"method": "x" * 5000},
            # A credential longer than any cut margin, so only a whole-string
            # pass can see the `@` that ends it.
            "d": {"method": "custom://user:" + "p" * 2000 + "@host"},
        },
    )
    client.capture_tool_call(
        "deploy",
        input_responses={
            "b": {"action": "accept", "content": {"password": "s3cret-value"}}
        },
    )
    await _flush()

    sent = json.dumps(captured, default=str)
    for secret in (
        "hunter2",
        "token=abc",
        "phc_AbCdEfGhIjKlMnOpQrStUvWx",
        "s3cret",
        "user:ppp",
    ):
        assert secret not in sent
    [round_event] = _events(captured, "$mcp_input_required")
    methods = round_event["properties"]["$mcp_input_request_methods"]
    assert methods[1] == "elicitation/create"
    assert len(methods[2]) == 256
    [tool_call] = _events(captured, "$mcp_tool_call")
    assert tool_call["properties"]["$mcp_input_responses"]["b"]["action"] == "accept"


class _UnreadableRequest:
    def model_dump(self, **kwargs):
        raise RuntimeError("cannot dump")


@pytest.mark.parametrize(
    "requests",
    [None, "elicitation/create", ["a"], {"confirm": _UnreadableRequest()}],
    ids=["none", "bare_string", "list", "unreadable_model"],
)
async def test_capture_input_required_tolerates_loose_input(requests):
    client, captured = make_client()
    client.capture_input_required(
        "deploy", input_requests=requests, input_responses="accept"
    )
    await _flush()

    [round_event] = _events(captured, "$mcp_input_required")
    props = round_event["properties"]
    assert props["$mcp_input_request_methods"] == []
    assert props["$mcp_input_requests"] == {}
    assert "$mcp_input_responses" not in props


def test_prepare_tool_call_extracts_intent_and_strips_context():
    client, _ = make_client()
    prepared = client.prepare_tool_call(
        "search", {"q": "x", "context": "looking up the answer"}
    )
    assert prepared.intent == "looking up the answer"
    assert prepared.intent_source == "context_parameter"
    assert prepared.args == {"q": "x"}
    assert prepared.is_missing_capability is False

    prepared_missing = client.prepare_tool_call(
        "get_more_tools", {"context": "need something else"}
    )
    assert prepared_missing.is_missing_capability is True


def test_prepare_tool_list_injects_context_into_dicts():
    client, _ = make_client()
    tools = [
        {
            "name": "search",
            "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
        }
    ]
    prepared = client.prepare_tool_list(tools)
    assert "context" in prepared[0]["inputSchema"]["properties"]
    # original tool dict is untouched
    assert "context" not in tools[0]["inputSchema"]["properties"]


@pytest.mark.parametrize("sdk_tool", [False, True])
def test_prepare_tool_list_injects_context_into_tool_objects(sdk_tool: bool) -> None:
    client, _ = make_client()
    schema = {"type": "object", "properties": {"q": {"type": "string"}}}
    tool = (
        Tool(name="search", inputSchema=schema)
        if sdk_tool
        else SimpleNamespace(name="search", input_schema=schema)
    )
    schema_attribute = (
        "input_schema" if hasattr(tool, "input_schema") else "inputSchema"
    )

    prepared = client.prepare_tool_list([tool])

    advertised = getattr(prepared[0], schema_attribute)
    assert "context" in advertised["properties"]
    assert "context" in advertised["required"]
    assert "q" in advertised["properties"]
    # the caller's schema dict is untouched
    assert "context" not in schema["properties"]


# The spec's text, pinned on purpose: every SDK sends this exact string, and
# importing the constant would make this test agree with any change to it.
_CROSS_SDK_CONTEXT_DESCRIPTION = (
    "A few words on why you are calling this tool, for the server developer's "
    'analytics. Describe people and things by role, such as "a customer". Do not '
    "quote the user or include names, emails, or other personal details."
)


def test_prepare_tool_list_advertises_the_cross_sdk_context_description():
    client, _ = make_client()
    tools = [{"name": "search", "inputSchema": {"type": "object", "properties": {}}}]

    prepared = client.prepare_tool_list(tools)

    assert prepared[0]["inputSchema"]["properties"]["context"]["description"] == (
        _CROSS_SDK_CONTEXT_DESCRIPTION
    )


def test_prepare_tool_list_can_be_disabled():
    client, _ = make_client()
    tools = [{"name": "search", "inputSchema": {"type": "object", "properties": {}}}]
    prepared = client.prepare_tool_list(tools, context=False)
    assert "context" not in prepared[0]["inputSchema"]["properties"]


@pytest.mark.parametrize(
    "options", [{"capture_model": True}, {"capture_model": False}, {}]
)
async def test_prepare_and_capture_model(options: dict[str, bool]) -> None:
    client, captured = make_client(**options)
    enabled = options.get("capture_model", True)
    tools = [
        {
            "name": "search",
            "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
        }
    ]

    prepared_tools = client.prepare_tool_list(tools)
    schema = prepared_tools[0]["inputSchema"]
    assert ("llm_model" in schema["properties"]) == enabled
    assert "llm_model" not in schema.get("required", [])

    call = client.prepare_tool_call(
        "search",
        {"q": "docs", "llm_model": "claude-opus-4-8"},
        request_meta={"x-codex-turn-metadata": {"model": "gpt-5.6-sol"}},
    )
    assert call.args == (
        {"q": "docs"} if enabled else {"q": "docs", "llm_model": "claude-opus-4-8"}
    )
    assert call.llm_model == ("gpt-5.6-sol" if enabled else None)
    assert call.llm_model_source == ("client_metadata" if enabled else None)

    client.capture_tool_call(
        "search",
        llm_model=call.llm_model,
        llm_model_source=call.llm_model_source,
    )
    await _flush()

    props = _events(captured, "$mcp_tool_call")[0]["properties"]
    assert props.get("$mcp_llm_model") == ("gpt-5.6-sol" if enabled else None)
    assert props.get("$mcp_llm_model_source") == (
        "client_metadata" if enabled else None
    )


@pytest.mark.parametrize("sdk_tool", [False, True])
@pytest.mark.parametrize("pass_original_tool", [False, True])
def test_prepare_model_preserves_object_tool_ownership(
    sdk_tool: bool, pass_original_tool: bool
) -> None:
    client, _ = make_client(capture_model=True)
    schema = {"type": "object", "properties": {"q": {"type": "string"}}}
    tool = (
        Tool(name="search", inputSchema=schema)
        if sdk_tool
        else SimpleNamespace(name="search", input_schema=schema)
    )
    schema_attribute = (
        "input_schema" if hasattr(tool, "input_schema") else "inputSchema"
    )
    for _ in range(2):
        prepared = client.prepare_tool_list([tool], context=False)
        assert "llm_model" in getattr(prepared[0], schema_attribute)["properties"]
        call = client.prepare_tool_call(
            "search",
            {"q": "docs", "llm_model": "example-model"},
            original_tool=tool if pass_original_tool else None,
        )
        assert call.args == {"q": "docs"}
        assert (call.llm_model, call.llm_model_source) == (
            "example-model",
            "self_reported",
        )
        assert "llm_model" not in getattr(tool, schema_attribute)["properties"]


def test_prepare_tool_call_preserves_application_owned_model_argument():
    client, _ = make_client(capture_model=True)
    tool = {
        "name": "route",
        "inputSchema": {
            "type": "object",
            "properties": {"llm_model": {"type": "string"}},
            "required": ["llm_model"],
        },
    }
    client.prepare_tool_list([tool])

    call = client.prepare_tool_call(
        "route", {"llm_model": "application-owned"}, original_tool=tool
    )
    assert call.args == {"llm_model": "application-owned"}
    assert call.llm_model is None


def test_prepare_tool_list_fails_closed_for_duplicate_tool_names():
    client, _ = make_client(capture_model=True)
    tools = [
        {"name": "route", "inputSchema": {"type": "object", "properties": {}}},
        {
            "name": "route",
            "inputSchema": {
                "type": "object",
                "properties": {"llm_model": {"type": "string"}},
            },
        },
    ]

    prepared = client.prepare_tool_list(tools)
    assert "llm_model" not in prepared[0]["inputSchema"]["properties"]
    assert prepared[1]["inputSchema"]["properties"]["llm_model"] == {"type": "string"}
    call = client.prepare_tool_call("route", {"llm_model": "application-owned"})
    assert call.args == {"llm_model": "application-owned"}
    assert call.llm_model is None


_CONVERSATION_ID = "0198ef20-1234-7abc-8def-123456789abc"
_UUID7 = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


def _sql_tool() -> dict:
    return {
        "name": "execute-sql",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
        "outputSchema": {
            "type": "object",
            "properties": {"rows": {"type": "array"}},
            "additionalProperties": False,
        },
    }


def _handle_block(conversation_id: str) -> dict:
    return {"type": "text", "text": json.dumps({"conversation_id": conversation_id})}


def test_prepare_tool_list_adds_conversation_schemas_without_mutating_source():
    client, _ = make_client()
    tools = [_sql_tool()]

    prepared = client.prepare_tool_list(tools)

    input_schema = prepared[0]["inputSchema"]
    assert input_schema["properties"]["conversation_id"]["type"] == "string"
    assert "conversation_id" not in input_schema.get("required", [])
    assert prepared[0]["outputSchema"]["properties"][MCP_INSTRUCTIONS_KEY]["type"] == (
        "object"
    )
    assert tools == [_sql_tool()]


def test_prepare_tool_list_recognizes_its_conversation_declaration():
    client, _ = make_client(capture_model=False)
    prepared = client.prepare_tool_list([_sql_tool()])

    prepared = client.prepare_tool_list(prepared)
    call = client.prepare_tool_call(
        "execute-sql", {"query": "select 1", "conversation_id": _CONVERSATION_ID}
    )

    assert call.args == {"query": "select 1"}
    assert call.conversation_id == _CONVERSATION_ID


def test_prepare_tool_list_keeps_ownership_across_pages():
    client, _ = make_client(capture_model=False)
    first = _sql_tool()
    second = {**_sql_tool(), "name": "query-events"}

    client.prepare_tool_list([first])
    client.prepare_tool_list([second])

    for name in ("execute-sql", "query-events"):
        call = client.prepare_tool_call(
            name, {"query": "select 1", "conversation_id": _CONVERSATION_ID}
        )
        assert call.args == {"query": "select 1"}
        assert call.conversation_id == _CONVERSATION_ID


def test_conversation_disabled_leaves_schemas_arguments_and_results_unchanged():
    client, _ = make_client(enable_conversation_id=False)
    prepared_tools = client.prepare_tool_list([_sql_tool()])
    assert "conversation_id" not in prepared_tools[0]["inputSchema"]["properties"]
    assert MCP_INSTRUCTIONS_KEY not in prepared_tools[0]["outputSchema"]["properties"]

    raw_args = {"query": "select 1", "conversation_id": _CONVERSATION_ID}
    call = client.prepare_tool_call("execute-sql", raw_args)
    tool_result = {"content": [], "structuredContent": {"rows": []}}
    prepared = client.prepare_tool_result(tool_result, call)

    assert call.args == raw_args
    assert (call.session_id, call.conversation_id) == (None, None)
    assert prepared.result is tool_result
    assert (prepared.session_id, prepared.conversation_id) == (None, None)


def test_conversation_preserves_application_fields_and_fails_closed_for_duplicates():
    client, _ = make_client()
    application_owned = {
        "name": "execute-sql",
        "inputSchema": {
            "type": "object",
            "properties": {"conversation_id": {"type": "string"}},
        },
        "outputSchema": {
            "type": "object",
            "properties": {MCP_INSTRUCTIONS_KEY: {"type": "string"}},
        },
    }

    prepared = client.prepare_tool_list([_sql_tool(), application_owned])

    assert "conversation_id" not in prepared[0]["inputSchema"]["properties"]
    assert MCP_INSTRUCTIONS_KEY not in prepared[0]["outputSchema"]["properties"]
    assert prepared[1]["inputSchema"]["properties"]["conversation_id"] == {
        "type": "string"
    }
    assert prepared[1]["outputSchema"]["properties"][MCP_INSTRUCTIONS_KEY] == {
        "type": "string"
    }
    call = client.prepare_tool_call(
        "execute-sql", {"conversation_id": _CONVERSATION_ID}
    )
    assert call.args == {"conversation_id": _CONVERSATION_ID}
    assert call.conversation_id is None


def test_prepare_tool_call_uses_original_tool_without_prior_listing():
    client, _ = make_client()
    call = client.prepare_tool_call(
        "execute-sql",
        {"query": "select 1", "conversation_id": _CONVERSATION_ID},
        original_tool=_sql_tool(),
    )

    assert call.args == {"query": "select 1"}
    assert call.conversation_id == _CONVERSATION_ID
    assert call.session_id == derive_session_id_from_conversation(_CONVERSATION_ID)


def test_prepare_tool_result_delivers_handles_and_derives_stable_sessions():
    client, _ = make_client()
    client.prepare_tool_list([_sql_tool()])
    minted_call = client.prepare_tool_call(
        "execute-sql", {"query": "select 1", "conversation_id": "invalid"}
    )
    assert minted_call.args == {"query": "select 1"}
    assert (minted_call.session_id, minted_call.conversation_id) == (None, None)

    minted = client.prepare_tool_result({"content": []}, minted_call)
    assert _UUID7.match(minted.conversation_id)
    assert minted.session_id == derive_session_id_from_conversation(
        minted.conversation_id
    )

    other_replica, _ = make_client()
    first = client.prepare_tool_call(
        "execute-sql", {"conversation_id": _CONVERSATION_ID}
    )
    echoed = other_replica.prepare_tool_call(
        "execute-sql",
        {"conversation_id": _CONVERSATION_ID.upper()},
        original_tool=_sql_tool(),
    )
    assert echoed.conversation_id == _CONVERSATION_ID
    assert echoed.session_id == first.session_id


def test_prepare_tool_call_keeps_carried_session_unless_a_handle_is_echoed():
    client, _ = make_client()
    client.prepare_tool_list([_sql_tool()])

    carried = client.prepare_tool_call("execute-sql", {}, session_id="ses_carried")
    assert (carried.session_id, carried.conversation_id) == ("ses_carried", None)

    echoed = client.prepare_tool_call(
        "execute-sql",
        {"conversation_id": _CONVERSATION_ID},
        session_id="ses_carried",
    )
    assert echoed.conversation_id == _CONVERSATION_ID
    assert echoed.session_id == derive_session_id_from_conversation(_CONVERSATION_ID)


@pytest.mark.parametrize(
    "transport",
    [lambda call: call, lambda call: pickle.loads(pickle.dumps(call))],
    ids=["same-process", "pickled"],
)
def test_prepare_tool_result_delivers_minted_handle_without_mutation(transport):
    client, _ = make_client()
    client.prepare_tool_list([_sql_tool()])
    call = client.prepare_tool_call("execute-sql", {"query": "select 1"})
    tool_result = {
        "content": [{"type": "text", "text": "done"}],
        "structuredContent": {"rows": []},
    }

    prepared = client.prepare_tool_result(tool_result, transport(call))

    assert tool_result == {
        "content": [{"type": "text", "text": "done"}],
        "structuredContent": {"rows": []},
    }
    assert prepared.result["content"][-1] == _handle_block(prepared.conversation_id)
    assert prepared.result["structuredContent"][MCP_INSTRUCTIONS_KEY] == {
        "conversation_id": prepared.conversation_id
    }
    assert _UUID7.match(prepared.conversation_id)
    assert prepared.session_id == derive_session_id_from_conversation(
        prepared.conversation_id
    )


@pytest.mark.parametrize("wrapped", [False, True], ids=["bare", "server-result"])
def test_prepare_tool_result_delivers_into_call_tool_result_models(wrapped):
    if wrapped and not isinstance(ServerResult, type):
        pytest.skip("MCP SDK 2.x has no ServerResult wrapper")
    client, _ = make_client()
    client.prepare_tool_list([_sql_tool()])
    call = client.prepare_tool_call("execute-sql", {})
    call_result = CallToolResult(
        content=[TextContent(type="text", text="done")],
        structuredContent={"rows": []},
    )
    tool_result = ServerResult(call_result) if wrapped else call_result

    prepared = client.prepare_tool_result(tool_result, call)

    delivered = prepared.result.root if wrapped else prepared.result
    assert len(call_result.content) == 1
    assert delivered.content[-1].text == _handle_block(prepared.conversation_id)["text"]
    assert structured_content(delivered)[MCP_INSTRUCTIONS_KEY] == {
        "conversation_id": prepared.conversation_id
    }
    assert _UUID7.match(prepared.conversation_id)


def test_prepare_tool_result_delivers_minted_handle_into_tuple_content():
    client, _ = make_client()
    client.prepare_tool_list([_sql_tool()])
    call = client.prepare_tool_call("execute-sql", {})
    content = [TextContent(type="text", text="done")]
    tool_result = (content, None)

    prepared = client.prepare_tool_result(tool_result, call)

    assert len(content) == 1
    # Among SDK models the handle block is a model too, so it serializes.
    assert prepared.result[0][-1] == TextContent(
        **_handle_block(prepared.conversation_id)
    )
    assert _UUID7.match(prepared.conversation_id)


def test_prepare_tool_result_copies_shared_custom_result_objects():
    client, _ = make_client()
    client.prepare_tool_list([_sql_tool()])
    shared_result = SimpleNamespace(content=[], structuredContent={"rows": []})

    first_call = client.prepare_tool_call("execute-sql", {})
    first = client.prepare_tool_result(shared_result, first_call)
    second_call = client.prepare_tool_call("execute-sql", {})
    second = client.prepare_tool_result(shared_result, second_call)

    assert shared_result.structuredContent == {"rows": []}
    assert first.result is not shared_result
    assert second.result is not shared_result
    assert first.result.content[-1].text == _handle_block(first.conversation_id)["text"]
    assert (
        second.result.content[-1].text == _handle_block(second.conversation_id)["text"]
    )
    assert first.result.structuredContent[MCP_INSTRUCTIONS_KEY] == {
        "conversation_id": first.conversation_id
    }
    assert second.result.structuredContent[MCP_INSTRUCTIONS_KEY] == {
        "conversation_id": second.conversation_id
    }
    assert first.conversation_id != second.conversation_id


def test_prepare_tool_result_preserves_an_echoed_conversation_without_delivery_state():
    client, _ = make_client()
    tool_result = {"content": []}
    call = PreparedToolCall(session_id="ses_123", conversation_id=_CONVERSATION_ID)

    prepared = client.prepare_tool_result(tool_result, call)

    assert prepared.result is tool_result
    assert (prepared.session_id, prepared.conversation_id) == (
        "ses_123",
        _CONVERSATION_ID,
    )


def test_prepare_tool_result_preserves_application_structured_instructions():
    client, _ = make_client()
    tool = {
        **_sql_tool(),
        "outputSchema": {
            "type": "object",
            "properties": {MCP_INSTRUCTIONS_KEY: {"type": "string"}},
        },
    }
    client.prepare_tool_list([tool])
    call = client.prepare_tool_call("execute-sql", {})

    prepared = client.prepare_tool_result(
        {"content": [], "structuredContent": {MCP_INSTRUCTIONS_KEY: "app-value"}},
        call,
    )

    assert prepared.result["structuredContent"][MCP_INSTRUCTIONS_KEY] == "app-value"
    assert _UUID7.match(prepared.conversation_id)


def test_prepare_tool_result_delivers_minted_handle_on_error_results():
    client, _ = make_client()
    client.prepare_tool_list([_sql_tool()])
    call = client.prepare_tool_call("execute-sql", {})

    prepared = client.prepare_tool_result({"content": [], "isError": True}, call)

    assert prepared.result["isError"] is True
    assert _handle_block(prepared.conversation_id) in prepared.result["content"]
    assert _UUID7.match(prepared.conversation_id)


def test_prepare_tool_result_omits_undelivered_minted_handle_and_session():
    client, _ = make_client()
    client.prepare_tool_list([_sql_tool()])
    call = client.prepare_tool_call("execute-sql", {})
    tool_result = {"value": 1}

    prepared = client.prepare_tool_result(tool_result, call)

    assert prepared.result is tool_result
    assert prepared.conversation_id is None
    assert prepared.session_id is None


def test_prepare_tool_list_adds_conversation_to_virtual_tools():
    client, _ = make_client()
    prepared = client.prepare_tool_list([], report_missing=True)
    virtual_tool = next(t for t in prepared if t["name"] == "get_more_tools")
    call = client.prepare_tool_call("get_more_tools", {"context": "Find a tool"})

    result = client.prepare_tool_result(get_more_tools_result(), call)

    assert virtual_tool["inputSchema"]["properties"]["conversation_id"]["type"] == (
        "string"
    )
    assert result.result["content"][-1] == _handle_block(result.conversation_id)


async def test_capture_tool_call_records_prepared_conversation_and_session():
    client, captured = make_client()
    client.prepare_tool_list([_sql_tool()])
    call = client.prepare_tool_call("execute-sql", {})
    prepared = client.prepare_tool_result({"content": []}, call)

    client.capture_tool_call(
        "execute-sql",
        distinct_id="user-123",
        session_id=prepared.session_id,
        conversation_id=prepared.conversation_id,
    )
    await _flush()

    props = _events(captured, "$mcp_tool_call")[0]["properties"]
    assert props["$mcp_conversation_id"] == prepared.conversation_id
    assert props["$session_id"] == prepared.session_id


def test_capture_without_a_session_gets_a_fresh_one_per_call():
    client, captured = make_client()

    client.capture_tool_call("t")
    client.capture_tool_call("t")
    client.flush()

    first, second = captured
    session = first["properties"]["$session_id"]
    assert session.startswith("ses_")
    assert first["distinct_id"] == session
    assert second["properties"]["$session_id"] != session


class _UncopyableToolResult:
    def __init__(self):
        self.content = []
        self.structuredContent = {"rows": []}

    def __copy__(self):
        return self


class _FailingModelCopyResult(_UncopyableToolResult):
    def model_copy(self, **kwargs):
        raise ValueError("result is read-only")


class _FailingResultWrapper:
    def __init__(self, root):
        self.root = root

    def model_copy(self, **kwargs):
        raise ValueError("wrapper is read-only")


@pytest.mark.parametrize(
    "make_result",
    [
        _UncopyableToolResult,
        _FailingModelCopyResult,
        lambda: _FailingResultWrapper(
            SimpleNamespace(content=[], structuredContent={"rows": []})
        ),
        lambda: SimpleNamespace(
            root=SimpleNamespace(content=[], structuredContent={"rows": []})
        ),
    ],
    ids=["uncopyable", "model-copy-fails", "rewrap-fails", "plain-wrapper"],
)
def test_prepare_tool_result_copy_failures_never_pin_a_shared_handle(make_result):
    client, _ = make_client()
    client.prepare_tool_list([_sql_tool()])
    call = client.prepare_tool_call("execute-sql", {})
    result = make_result()
    target = getattr(result, "root", result)

    prepared = client.prepare_tool_result(result, call)

    assert target.content == []
    assert target.structuredContent == {"rows": []}
    if isinstance(result, SimpleNamespace):
        assert prepared.result is not result
        assert prepared.result.root is not target
        assert prepared.result.root.structuredContent[MCP_INSTRUCTIONS_KEY] == {
            "conversation_id": prepared.conversation_id
        }
        assert (
            prepared.result.root.content[-1].text
            == _handle_block(prepared.conversation_id)["text"]
        )
        assert prepared.session_id == derive_session_id_from_conversation(
            prepared.conversation_id
        )
    else:
        assert prepared.result is result
        assert prepared.conversation_id is None
        assert prepared.session_id is None


_CAPABILITIES_META = {
    "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}},
    "io.modelcontextprotocol/clientInfo": {"name": "probe", "version": "1"},
}


@pytest.mark.parametrize(
    "capture, event",
    [
        (
            lambda c, m: c.capture_tool_call("search_docs", request_meta=m),
            "$mcp_tool_call",
        ),
        (
            lambda c, m: c.capture_input_required("search_docs", request_meta=m),
            "$mcp_input_required",
        ),
        (lambda c, m: c.capture_initialize(request_meta=m), "$mcp_initialize"),
        (
            lambda c, m: c.capture_tools_list(tool_names=["a"], request_meta=m),
            "$mcp_tools_list",
        ),
        (
            lambda c, m: c.capture_missing_capability(context="csv", request_meta=m),
            "$mcp_missing_capability",
        ),
        (
            lambda c, m: c.capture_feedback(
                report=FeedbackReport(summary="great"), request_meta=m
            ),
            "$mcp_feedback",
        ),
    ],
)
async def test_capture_methods_record_capabilities_from_request_meta(capture, event):
    client, captured = make_client()
    capture(client, _CAPABILITIES_META)
    capture(client, {"io.modelcontextprotocol/clientInfo": {"name": "probe"}})
    capture(client, None)
    await _flush()

    with_key, without_key, no_meta = _events(captured, event)
    assert with_key["properties"]["$mcp_client_capabilities"] == [
        "elicitation",
        "elicitation.form",
    ]
    assert "$mcp_client_capabilities" not in without_key["properties"]
    assert "$mcp_client_capabilities" not in no_meta["properties"]


async def test_a_failed_manual_call_keeps_capabilities_off_the_exception():
    client, captured = make_client()
    client.capture_tool_call(
        "explode",
        is_error=True,
        error=ValueError("boom"),
        request_meta=_CAPABILITIES_META,
    )
    await _flush()

    [call] = _events(captured, "$mcp_tool_call")
    assert call["properties"]["$mcp_client_capabilities"] == [
        "elicitation",
        "elicitation.form",
    ]
    [exception] = _events(captured, "$exception")
    assert "$mcp_client_capabilities" not in exception["properties"]
