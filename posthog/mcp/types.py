# Portions of this package are derived from MCPCat/mcpcat-typescript-sdk
# Copyright (c) 2025 MCPcat
# Licensed under the MIT License: https://github.com/MCPCat/mcpcat-typescript-sdk/blob/main/LICENSE

"""Shared types for the MCP analytics SDK.

The internal ``Event``/``McpEvent`` is modeled as a ``dict`` (typed via
``TypedDict``, ``total=False``) to faithfully mirror the TypeScript SDK's plain
objects: the pipeline shallow-copies with ``{**event}``, reads fields with
``.get()``, and JSON-serializes the whole event for byte-size budgeting. Keys
are snake_case internally; ``posthog_events`` maps them to the ``$mcp_*`` wire
keys. Public option/identity shapes (added with the server adapters) are
dataclasses for a nicer API.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Generic,
    List,
    Literal,
    Optional,
    TypedDict,
    TypeVar,
    Union,
)

from .logger import LoggerFn

__all__ = [
    "MCPAnalyticsOptions",
    "MCPAnalyticsContextOptions",
    "MCPAnalyticsModelOptions",
    "MCPAnalyticsModelSource",
    "UserIdentity",
    "CaptureEventData",
    "CollectFeedbackConfig",
    "CollectFeedbackOptions",
    "FeedbackReport",
    "FeedbackSentiment",
    "FeedbackType",
    "InputAliasMap",
    "PreparedToolCall",
    "ShouldRecordInputKeyFn",
    "ToolErrorClassification",
    "ToolErrorContext",
    "ToolInputOptions",
]

JsonRecord = Dict[str, Any]

# PostHog error-tracking properties (the ``$exception_list`` / ``$exception_level`` shape).
ErrorProperties = Dict[str, Any]

MCPAnalyticsIntentSource = str  # "context_parameter" | "inferred"
MCPAnalyticsModelSource = Literal["client_metadata", "self_reported"]

# Internal MCP event as it flows through the SDK before capture. Modeled as a
# plain dict (constructed and read with ``.get()`` throughout) to mirror the TS
# plain-object pipeline. Snake_case keys map to the ``$mcp_*`` wire keys in
# ``posthog_events``. Known keys: callback_event_options, client_name,
# client_version, conversation_id, duration, error, error_expected,
# error_status, error_type,
# event_name, event_options, event_type, groups, id, identify_actor_data,
# identify_actor_given_id, is_error, listed_tool_names, parameters, properties,
# resource_name, response, response_bytes, server_name, server_version, session_id,
# session_source, timestamp, tool_category, tool_description, user_intent,
# user_intent_source, llm_model, llm_model_source.
Event = Dict[str, Any]
McpEvent = Dict[str, Any]


class PostHogCaptureEvent(TypedDict, total=False):
    """A fully-built payload ready for ``Client.capture()``."""

    distinct_id: str
    event: str
    properties: Dict[str, Any]
    options: Dict[str, Any]
    timestamp: datetime


# Hook invoked for every event just before capture. Return the (possibly
# mutated) event to send it, or a nullish value to drop it. May be sync or async.
BeforeSendFn = Callable[
    [PostHogCaptureEvent],
    Union[Optional[PostHogCaptureEvent], Awaitable[Optional[PostHogCaptureEvent]]],
]


@dataclass
class UserIdentity:
    """Resolved identity for a session. ``distinct_id`` becomes ``distinct_id``;
    ``properties`` go to ``$set``; ``groups`` (``{group_type: group_key}``) are
    stamped on every event as ``$groups``."""

    distinct_id: str
    properties: Optional[JsonRecord] = None
    groups: Optional[Dict[str, str]] = None


@dataclass
class MCPAnalyticsContextOptions:
    description: Optional[str] = None


@dataclass
class MCPAnalyticsModelOptions:
    """Configure the model field injected into tool input schemas."""

    description: Optional[str] = None


FeedbackType = Literal["missing_capability", "issue", "praise", "other"]
FeedbackSentiment = Literal["positive", "neutral", "negative", "mixed"]

# Route each report to a real backend. Return a string (sync or async) to replace
# the default acknowledgement text; a raise is logged and falls back to it.
OnFeedbackFn = Callable[["FeedbackReport"], Any]  # -> Optional[str] | awaitable


@dataclass
class CollectFeedbackOptions:
    """Object form of the ``collect_feedback`` option (``True`` uses the defaults)."""

    # Rename the ``send_feedback`` virtual tool. Set once so the tool is
    # advertised and detected under the same name.
    tool_name: Optional[str] = None
    # Replace the default tool description.
    description: Optional[str] = None
    # Host-specific fields merged into the tool's advertised input schema (plain
    # JSON Schema fragments, keyed by property name). Each declared key is
    # captured as a ``$mcp_feedback_<key>`` event property through the standard
    # sanitize/redact/truncate pipeline; arguments the agent invents beyond the
    # schema are never captured. A key that collides with a core field or an
    # SDK-injected argument raises at configuration time.
    extra_properties: Optional[Dict[str, Dict[str, Any]]] = None
    # Keys of ``extra_properties`` to advertise as required.
    extra_required: Optional[List[str]] = None
    # ``instrument()`` path only — a custom dispatcher routes reports itself via
    # :attr:`PreparedToolCall.feedback_report`. The ``$mcp_feedback`` event is
    # captured whether or not the handler raises.
    on_feedback: Optional[OnFeedbackFn] = None


# The ``collect_feedback`` option: ``True``/``False`` or the object form.
CollectFeedbackConfig = Union[bool, CollectFeedbackOptions]


@dataclass
class FeedbackReport:
    """One parsed ``send_feedback`` call, as handed to ``on_feedback`` and the
    custom dispatcher."""

    # Invalid or missing values fall back to ``other``.
    feedback_type: str = "other"
    # One-sentence summary; empty string when the agent omitted it.
    summary: str = ""
    sentiment: Optional[str] = None
    friction_points: Optional[str] = None
    suggested_improvement: Optional[str] = None
    details: Optional[str] = None
    # The existing tool the feedback is about (the ``tool_name`` argument).
    tool_name: Optional[str] = None
    task_completed: Optional[bool] = None
    # Values of the declared ``extra_properties`` fields that match their
    # declared ``type``/``enum``. A value the agent sent with the wrong shape is
    # left out (find it in ``raw`` if you need it), so these are safe to trust
    # as declared.
    extras: JsonRecord = field(default_factory=dict)
    # The full raw arguments, for the handler only — never captured.
    raw: JsonRecord = field(default_factory=dict)


# request is a JSON-RPC-shaped dict; extra carries session_id / headers.
IdentifyFn = Callable[
    ..., Any
]  # (request, extra) -> Optional[UserIdentity] | awaitable
IntentFallbackFn = Callable[..., Any]  # (request, extra) -> Optional[str] | awaitable
EventPropertiesFn = Callable[..., Any]  # (request, extra) -> Optional[dict] | awaitable
EventOptionsFn = Callable[..., Any]  # (request, extra) -> Optional[dict] | awaitable
InputAliasMap = Dict[str, List[str]]


class ToolInputKeyDetails(TypedDict):
    declared: bool


ShouldRecordInputKeyFn = Callable[[str, ToolInputKeyDetails], bool]
ResolveInputAliasesFn = Callable[[str], Optional[InputAliasMap]]


@dataclass
class ToolInputOptions:
    """Configure safe tool input field-name capture."""

    should_record_input_key: Optional[ShouldRecordInputKeyFn] = None
    input_aliases: Optional[InputAliasMap] = None


@dataclass(frozen=True)
class ToolErrorContext:
    """One failed tool call, as handed to ``classify_error``."""

    tool_name: str
    # The `$mcp_error_type` the call has without a classification.
    error_type: str
    # The `$mcp_error_message` of the call: redacted, cut to size, and a
    # placeholder when `capture_error_messages` is off. An event over 100 KiB can
    # lose its details, so the classifier can see a message the event does not have.
    error_message: str
    # The exception the tool raised, without the wrapper the MCP SDK puts around
    # it, or else the `isError` result the tool returned. The client gets that same
    # object, so treat it as read-only.
    error: Any


@dataclass(frozen=True)
class ToolErrorClassification:
    """What ``classify_error`` says about a failed tool call. Leave out either
    field to keep what the SDK would send."""

    # A low-cardinality label, sent as `$mcp_error_type`. Prefer `validation`,
    # `permission`, `missing_context`, `not_found`, `timeout`, `rate_limited`,
    # `api_4xx`, `api_5xx`, `cancelled`, `input_required` or `internal`, so
    # failures group the same way across servers. Do not pass the error's own
    # text, which can hold a secret.
    error_type: Optional[str] = None
    # Whether the server returns this error by design, sent as
    # `$mcp_error_expected`.
    expected: Optional[bool] = None


ClassifyErrorFn = Callable[[ToolErrorContext], Optional[ToolErrorClassification]]


@dataclass
class MCPAnalyticsOptions:
    """Configuration for ``instrument()``. Mirrors the TypeScript SDK's options."""

    logger: Optional[LoggerFn] = None
    report_missing: bool = False
    # Rename the `get_more_tools` virtual tool. Use it when a real tool of yours
    # already owns the default name: the real tool wins, so without a rename no
    # `$mcp_missing_capability` events are captured at all.
    missing_capability_tool_name: Optional[str] = None
    enable_conversation_id: bool = True
    enable_exception_autocapture: bool = True
    # Inject a required `context` parameter on every tool to capture user intent.
    context: Union[bool, MCPAnalyticsContextOptions] = True
    # Identify the calling user — a callable (request, extra) -> UserIdentity|None
    # (sync or async), or a static UserIdentity.
    identify: Optional[Union[IdentifyFn, UserIdentity]] = None
    # Called when a tool is invoked without an explicit `context` argument.
    intent_fallback: Optional[IntentFallbackFn] = None
    # Inspect/modify/drop each event right before it is sent to PostHog.
    before_send: Optional[BeforeSendFn] = None
    # Extra properties merged onto every auto-captured event.
    event_properties: Optional[EventPropertiesFn] = None
    # Capture the model from recognized client metadata, falling back to an
    # SDK-injected llm_model argument. On by default; False disables capture.
    capture_model: Union[bool, MCPAnalyticsModelOptions] = True
    # Inject the `send_feedback` virtual tool so agents can send feedback about
    # this server to its developers — a missing capability (the priority
    # category), a tool that failed or confused them, or praise. Calls to it emit
    # `$mcp_feedback` (never a `$mcp_tool_call`). Off by default. `True` uses the
    # defaults; the object form renames the tool, replaces its description,
    # declares host-specific extra_properties, or wires an on_feedback handler.
    # Covers what `report_missing` covers (as feedback_type "missing_capability"),
    # so new integrations should enable only one of the two.
    collect_feedback: Union[bool, CollectFeedbackOptions] = False
    # Exact deployment identifier recorded as `$mcp_server_build`. Use an
    # immutable value such as a Git commit SHA or a container image digest.
    server_build: Optional[str] = None
    # Decide which top-level argument names `$mcp_input_keys` records. The
    # default records only names that the server's input schema declares.
    should_record_input_key: Optional[ShouldRecordInputKeyFn] = None
    # Return the alternative names that one tool accepts. The SDK records alias
    # use but does not change tool arguments.
    resolve_input_aliases: Optional[ResolveInputAliasesFn] = None
    # Return the original tool descriptor for a low-level server. The SDK uses
    # its input schema to remove only PostHog-owned arguments on a fresh server
    # instance that did not serve tools/list.
    resolve_original_tool: Optional[Callable[[str], Any]] = None
    # Send `$mcp_initialize` for each `initialize` handshake. On by default.
    # False sends no `$mcp_initialize`. Nothing else changes.
    send_initialize_event: bool = True
    # Send `$mcp_tools_list` for each `tools/list`. On by default. False sends
    # no `$mcp_tools_list`. Nothing else changes: tools keep their injected
    # arguments, and the virtual tools stay listed.
    send_tools_list_event: bool = True
    # Capture options, such as `process_person_profile`, for every
    # auto-captured event: a callable (request, extra) -> dict | None, sync or
    # async, called for the same events as `event_properties`. An event without
    # an identity always sends `process_person_profile: False`.
    event_options: Optional[EventOptionsFn] = None
    # Send tool arguments as `$mcp_parameters`. On by default. False sends no
    # `$mcp_parameters` on any event and never reads the argument values.
    # Argument names (`$mcp_input_keys`) and the injected arguments (intent,
    # model, conversation id) are still captured.
    capture_parameters: bool = True
    # Send tool results as `$mcp_response`. On by default. False sends no
    # `$mcp_response` on `$mcp_tool_call`, and keeps only the method (and an
    # elicitation's mode) of each request in `$mcp_input_requests`. The result
    # is still measured, and only its size is sent, as `$mcp_response_bytes`,
    # rounded up to 1 KB.
    capture_responses: bool = True
    # Send a failure's text as `$mcp_error_message` and the `$exception`
    # value. On by default. False sends `Tool <name> returned an error` in both
    # (`tools/list` or `resources/read` in place of the tool for those
    # requests). The failure, its type and its status are still captured.
    # An `isError` result's content is governed by `capture_responses`.
    capture_error_messages: bool = True
    # Say what kind of failure a tool call ended in, and whether you expect it.
    # Called once, synchronously, for every `tools/call` that raises or returns
    # an `isError` result. An expected error keeps `$mcp_is_error: true`, and
    # PostHog leaves it out of failure rates. An exception raised here is logged
    # and changes nothing. Not called for an unknown tool, the virtual tools, or
    # a call the framework ended while it waited for input.
    classify_error: Optional[ClassifyErrorFn] = None


@dataclass
class CaptureEventData:
    """Payload for the custom-event handle returned by ``instrument()``."""

    event: str
    properties: Optional[JsonRecord] = None


@dataclass
class PreparedToolCall:
    """Result of :meth:`PostHogMCP.prepare_tool_call`: the intent pulled off the
    call, the arguments with the injected ``context`` stripped, and whether the
    call targeted the ``get_more_tools`` virtual tool."""

    args: Optional[JsonRecord] = None
    intent: Optional[str] = None
    intent_source: Optional[str] = None
    is_missing_capability: bool = False
    llm_model: Optional[str] = None
    llm_model_source: Optional[MCPAnalyticsModelSource] = None
    # True when the call targeted the ``send_feedback`` virtual tool AND the
    # constructor's ``collect_feedback`` option is set. Always False without that
    # opt-in, so a real tool that happens to use the name is never shadowed.
    is_feedback: bool = False
    # The parsed report, set only when ``is_feedback`` is True. Pass it to
    # ``PostHogMCP.capture_feedback`` and to your own feedback backend, then
    # reply with ``send_feedback_result()`` or a custom text.
    feedback_report: Optional[FeedbackReport] = None
    # The transport session, or the session derived from an echoed handle.
    session_id: Optional[str] = None
    # A valid handle that the agent echoed. Capture the value from
    # ``PostHogMCP.prepare_tool_result`` because a new handle is set there only
    # after it reaches the client.
    conversation_id: Optional[str] = None
    # Delivery state for ``prepare_tool_result``. Plain data, so a prepared call
    # survives a copy or pickle across workers.
    _conversation_state: Optional[PreparedConversationState] = field(
        default=None, repr=False
    )


@dataclass(frozen=True)
class PreparedConversationState:
    """How :meth:`PostHogMCP.prepare_tool_result` may deliver the handle."""

    minted_conversation_id: Optional[str] = None
    output_instructions: bool = False


TResult = TypeVar("TResult")


@dataclass
class PreparedToolResult(Generic[TResult]):
    """Result of :meth:`PostHogMCP.prepare_tool_result`."""

    # The result to return to the MCP client.
    result: TResult
    # The resolved session id to use when capturing this call.
    session_id: Optional[str] = None
    # The conversation handle to capture, set only if it reached the client.
    conversation_id: Optional[str] = None
    # Set when the result is an `input_required` round: its `inputRequests`, to
    # pass to `capture_input_required`. `None` for every other result.
    input_requests: Optional[Dict[str, Any]] = None


@dataclass
class SessionInfo:
    client_name: Optional[str] = None
    client_version: Optional[str] = None
    server_name: Optional[str] = None
    server_version: Optional[str] = None
    sdk_language: str = "Python"
    sdk_version: Optional[str] = None
    ip_address: Optional[str] = None
    identify_actor_given_id: Optional[str] = None
    identify_actor_data: JsonRecord = field(default_factory=dict)
    identify_actor_groups: Optional[Dict[str, str]] = None
