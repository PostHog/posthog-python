# Portions of this package are derived from MCPCat/mcpcat-typescript-sdk
# Copyright (c) 2025 MCPcat
# Licensed under the MIT License: https://github.com/MCPCat/mcpcat-typescript-sdk/blob/main/LICENSE

"""Translate a processed internal ``Event`` into 1-2 ``PostHogCaptureEvent``
payloads (the main ``$mcp_*`` event plus an optional ``$exception`` sibling)."""

from __future__ import annotations

from datetime import datetime, timezone
from itertools import islice
from typing import Any, Dict, List, Optional, Tuple

from posthog.capture_event import _fill_library, _merge_groups
from posthog.version import VERSION

from .constants import (
    POSTHOG_MCP_ANALYTICS_SOURCE,
    POSTHOG_MCP_LIB_NAME,
    PostHogMCPAnalyticsEvent,
    PostHogMCPAnalyticsProperty,
)
from ._event_types import MCPAnalyticsEventType
from ._exceptions import cause_chain
from .logger import warn
from .types import Event, PostHogCaptureEvent

_BUILT_IN_EVENT_NAME_BY_TYPE = {
    MCPAnalyticsEventType.CUSTOM: PostHogMCPAnalyticsEvent.CUSTOM,
    MCPAnalyticsEventType.MCP_FEEDBACK: PostHogMCPAnalyticsEvent.FEEDBACK,
    MCPAnalyticsEventType.MCP_INPUT_REQUIRED: PostHogMCPAnalyticsEvent.INPUT_REQUIRED,
    MCPAnalyticsEventType.MCP_MISSING_CAPABILITY: PostHogMCPAnalyticsEvent.MISSING_CAPABILITY,
    MCPAnalyticsEventType.MCP_INITIALIZE: PostHogMCPAnalyticsEvent.INITIALIZE,
    MCPAnalyticsEventType.MCP_PROMPTS_GET: PostHogMCPAnalyticsEvent.PROMPT_GET,
    MCPAnalyticsEventType.MCP_PROMPTS_LIST: PostHogMCPAnalyticsEvent.PROMPTS_LIST,
    MCPAnalyticsEventType.MCP_RESOURCES_LIST: PostHogMCPAnalyticsEvent.RESOURCES_LIST,
    MCPAnalyticsEventType.MCP_RESOURCES_READ: PostHogMCPAnalyticsEvent.RESOURCE_READ,
    MCPAnalyticsEventType.MCP_TOOLS_CALL: PostHogMCPAnalyticsEvent.TOOL_CALL,
    MCPAnalyticsEventType.MCP_TOOLS_LIST: PostHogMCPAnalyticsEvent.TOOLS_LIST,
    MCPAnalyticsEventType.MCP_UNKNOWN_TOOL: "$mcp_unknown_tool",
}

_P = PostHogMCPAnalyticsProperty

# `$mcp_session_source` is `conversation`, `transport`, `client_metadata` or
# `generated`. A session token and a transport MCP session id are both transport
# carried, so they share one value, and the SDK generates a request's own session.
_WIRE_SESSION_SOURCE = {
    "token": "transport",
    "mcp": "transport",
    "request": "generated",
}


def _get_distinct_id(event: Event) -> str:
    return (
        event.get("identify_actor_given_id") or event.get("session_id") or "anonymous"
    )


def _get_timestamp(event: Event) -> datetime:
    return event.get("timestamp") or datetime.now(timezone.utc)


def build_posthog_capture_events(
    event: Event, enable_exception_autocapture: bool = True
) -> List[PostHogCaptureEvent]:
    options = _get_options(event)
    if event.get("withhold_error_text") and event.get("error"):
        event = _without_error_text(event)
    batch = [_build_capture_event(event, dict(options))]
    if (
        event.get("is_error")
        and event.get("error")
        and enable_exception_autocapture is not False
    ):
        batch.append(_build_exception_event(event, dict(options)))
    for capture in batch:
        _fill_library(capture["properties"], (POSTHOG_MCP_LIB_NAME, VERSION), None)
    return batch


def _build_capture_event(event: Event, options: Dict[str, Any]) -> PostHogCaptureEvent:
    properties: Dict[str, Any] = {
        _P.INTERFACE: "mcp",
        _P.SOURCE: POSTHOG_MCP_ANALYTICS_SOURCE,
    }
    _add_session_id(event, properties)
    _add_conversation_id(event, properties)
    _add_common_properties(event, properties)
    _add_custom_properties(event, properties)
    _add_groups(event, properties)
    _add_server_build(event, properties)
    _add_client_capabilities(event, properties)

    event_name = (
        event.get("event_name") or _BUILT_IN_EVENT_NAME_BY_TYPE[event["event_type"]]
    )
    return {
        "event": event_name,
        "distinct_id": _get_distinct_id(event),
        "properties": properties,
        "options": options,
        "timestamp": _get_timestamp(event),
    }


def _add_session_id(event: Event, properties: Dict[str, Any]) -> None:
    session_id = event.get("session_id")
    if isinstance(session_id, str) and len(session_id) > 0:
        properties[_P.SESSION_ID] = session_id
    session_source = event.get("session_source")
    if session_source:
        properties[_P.SESSION_SOURCE] = _WIRE_SESSION_SOURCE.get(
            session_source, session_source
        )


def _add_conversation_id(event: Event, properties: Dict[str, Any]) -> None:
    conversation_id = event.get("conversation_id")
    if conversation_id is not None and conversation_id != "":
        properties[_P.CONVERSATION_ID] = conversation_id


def _add_groups(event: Event, properties: Dict[str, Any]) -> None:
    """Merge the typed groups over a custom ``$groups`` property, key by key."""
    groups = event.get("groups")
    if groups:
        _merge_groups(properties, groups)


def _event_options(value: Any, source: str) -> Dict[str, Any]:
    """Return a copy of caller options, or ``{}`` when they are not a dict."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        warn(
            f"{source} must be a dict, got {type(value).__name__}. "
            "Sending the event without them."
        )
        return {}
    return dict(value)


def _get_options(event: Event) -> Dict[str, Any]:
    # Per-call options win over the callback's, key by key.
    options = {
        **_event_options(
            event.get("callback_event_options"), "The event_options callback result"
        ),
        **_event_options(event.get("event_options"), "event_options"),
    }
    # Without a resolved identity the distinct id is just the session id, so
    # processing a person profile would mint one anonymous person per session.
    # Applied last, so it beats caller options and any custom
    # $process_person_profile property.
    if not event.get("identify_actor_given_id"):
        options["process_person_profile"] = False
    return options


def _is_tool_call(event: Event) -> bool:
    return event.get("event_type") == MCPAnalyticsEventType.MCP_TOOLS_CALL


def _add_common_properties(event: Event, properties: Dict[str, Any]) -> None:
    _add_resource_properties(event, properties)
    if (
        event.get("listed_tool_names")
        and len(event["listed_tool_names"]) > 0
        and event.get("event_type") == MCPAnalyticsEventType.MCP_TOOLS_LIST
    ):
        properties[_P.LISTED_TOOL_NAMES] = event["listed_tool_names"]
    if event.get("duration") is not None:
        properties[_P.DURATION_MS] = event["duration"]
    # HTTP header fields are set only by the request that carried them.
    _add_truthy_properties(
        event,
        properties,
        (
            ("server_name", _P.SERVER_NAME),
            ("server_version", _P.SERVER_VERSION),
            ("client_name", _P.CLIENT_NAME),
            ("client_version", _P.CLIENT_VERSION),
            ("client_user_agent", _P.CLIENT_USER_AGENT),
            ("vendor_client", _P.VENDOR_CLIENT),
            ("protocol_version", _P.PROTOCOL_VERSION),
            ("user_intent", _P.INTENT),
            ("user_intent_source", _P.INTENT_SOURCE),
            ("llm_model", _P.LLM_MODEL),
            ("llm_model_source", _P.LLM_MODEL_SOURCE),
        ),
    )
    if event.get("is_error") is not None:
        properties[_P.IS_ERROR] = event["is_error"]
    if event.get("is_error"):
        _add_error_details(event, properties)
    _add_payload_properties(event, properties)


# The dispatch wrappers that say nothing the event does not already say: the
# exception names each one surfaces as, and the message it stamps. The message is
# what makes a match specific — `MCPError` is the shared base class mcp 2.x
# re-raises a failed read as, and the resource path stacks two wrappers. mcp 1.x's
# own `ResourceError` is deliberately absent: it keeps the handler's message in
# its text, so reporting it loses nothing.
_DISPATCH_WRAPPERS = (
    (("ToolError", "UnexpectedToolError"), "Error executing tool"),
    (("ToolError",), "Error calling tool '"),
    (("MCPError", "UnexpectedResourceError"), "Error reading resource"),
)

# Where the SDKs define their dispatch wrappers: mcp.server.fastmcp.exceptions
# (mcp 1.x), mcp.server.mcpserver.exceptions and mcp.shared.exceptions (mcp 2.x),
# fastmcp.exceptions (standalone fastmcp). An application's own exception carries
# its own module, so a matching name alone must not unwrap it.
_SDK_MODULE_PREFIXES = ("mcp.", "fastmcp.")


def _is_dispatch_wrapper(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    if not str(entry.get("module") or "").startswith(_SDK_MODULE_PREFIXES):
        return False
    value = str(entry.get("value", ""))
    return any(
        entry.get("type") in names and value.startswith(message)
        for names, message in _DISPATCH_WRAPPERS
    )


def _primary_exception(error: Any) -> Dict[str, Any]:
    """Pick the ``$exception_list`` entry that carries the failure reason.

    The MCP SDK's tool dispatch re-raises whatever a tool raised as a
    ``ToolError`` whose message starts ``Error executing tool <name>``, and
    mcp >= 2.1 masks the original text out of that message entirely, keeping
    it only on ``__cause__`` — the next entry of the chain here. Resource
    dispatch does the same on mcp 2.x, with two stacked wrappers and the uri in
    place of the tool name. The wrapper says nothing the event's tool or resource
    name does not already say, so the scalars step past every consecutive wrapper
    (a tool invoking a failing tool is wrapped once per dispatch) to the first
    real exception.
    """
    exception_list = error.get("$exception_list") if isinstance(error, dict) else None
    if not isinstance(exception_list, list) or not exception_list:
        return {}
    entry = exception_list[_dispatch_wrapper_count(exception_list)]
    return entry if isinstance(entry, dict) else {}


def _dispatch_wrapper_count(exception_list: List[Any]) -> int:
    count = 0
    while (
        count + 1 < len(exception_list)
        and isinstance(exception_list[count + 1], dict)
        and _is_dispatch_wrapper(exception_list[count])
    ):
        count += 1
    return count


def raised_by_tool(error: Any, captured: Dict[str, Any]) -> Any:
    """The tool's own exception behind ``error``: the one ``$mcp_error_type``
    names, past the same dispatch wrappers. ``captured`` is what
    ``capture_exception`` built from ``error``. Any other value is returned as
    it is."""
    if not isinstance(error, BaseException):
        return error
    wrappers = _dispatch_wrapper_count(captured.get("$exception_list") or [])
    return next(islice(cause_chain(error), wrappers, None), error)


def is_error_type(value: Any) -> bool:
    """Whether ``value`` names a failure category. A blank one counts as none,
    so the next source applies."""
    return isinstance(value, str) and value.strip() != ""


def _error_type(event: Event) -> Optional[str]:
    # An explicit coarse category (e.g. "validation", "timeout") beats the
    # thrown type; a custom dispatcher can pass one that means something to the
    # product, where the class name rarely does.
    explicit = event.get("error_type")
    if is_error_type(explicit):
        return explicit
    return _primary_exception(event.get("error")).get("type")


def sent_error_details(event: Event) -> Tuple[Optional[str], Optional[str]]:
    """The ``$mcp_error_type`` and ``$mcp_error_message`` that a sanitized and
    truncated ``event`` sends."""
    if event.get("withhold_error_text") and event.get("error"):
        event = _without_error_text(event)
    return _error_type(event), _primary_exception(event.get("error")).get("value")


def _without_error_text(event: Event) -> Event:
    """``event`` with every exception value replaced by a message that names
    only the tool or method that failed. Runs after sanitizing and truncating,
    so the name in the message is the one the event sends. The type
    ``_primary_exception`` picks is pinned first, because a dispatch wrapper is
    recognized by its text."""
    error = event["error"]
    subject = (
        f"Tool {event.get('resource_name')}"
        if _is_tool_call(event)
        else str(event.get("event_type", "")).removeprefix("mcp:")
    )
    return {
        **event,
        "error_type": _error_type(event),
        "error": {
            **error,
            "$exception_list": [
                _without_text(entry, f"{subject} returned an error")
                if isinstance(entry, dict)
                else entry
                for entry in error.get("$exception_list") or []
            ],
        },
    }


def _dict_or_empty(value: Any) -> Dict[str, Any]:
    """Truncation flattens nested values past its depth budget to ``"[Object]"``."""
    return value if isinstance(value, dict) else {}


def _without_text(entry: Dict[str, Any], placeholder: str) -> Dict[str, Any]:
    """``entry`` with ``placeholder`` as its value and no non-numeric ``errno``,
    which an ``OSError`` built from strings carries as text."""
    meta = _dict_or_empty(_dict_or_empty(entry.get("mechanism")).get("meta"))
    errno = _dict_or_empty(meta.get("errno"))
    result = {**entry, "value": placeholder}
    if errno and not isinstance(errno.get("number"), int):
        result["mechanism"] = {
            **entry["mechanism"],
            "meta": {k: v for k, v in meta.items() if k != "errno"},
        }
    return result


def _add_error_details(event: Event, properties: Dict[str, Any]) -> None:
    """Surface the failure reason on the primary event itself.

    Without these the dashboard has to join to the ``$exception`` sibling to
    know *why* a call failed — and that sibling can be switched off with
    ``enable_exception_autocapture``, or never emitted when no error value was
    passed. Both values are read off the ``$exception_list`` the sibling would
    carry — the sibling keeps the full chain while the scalars carry the entry
    ``_primary_exception`` picks; the message is already bounded to
    ``_MAX_ERROR_MESSAGE_LENGTH`` because truncation runs before this mapping.
    """
    error_type = _error_type(event)
    if error_type:
        properties[_P.ERROR_TYPE] = error_type
    message = _primary_exception(event.get("error")).get("value")
    if message:
        properties[_P.ERROR_MESSAGE] = message
    if isinstance(event.get("error_expected"), bool):
        properties[_P.ERROR_EXPECTED] = event["error_expected"]
    if event.get("error_status") is not None:
        properties[_P.ERROR_STATUS] = event["error_status"]


def _add_custom_properties(event: Event, properties: Dict[str, Any]) -> None:
    custom = event.get("properties")
    if custom:
        for key, value in custom.items():
            # Only the request's own `_meta` sets it, and never on `$exception`.
            if key != _P.CLIENT_CAPABILITIES:
                properties[key] = value


def _add_server_build(event: Event, properties: Dict[str, Any]) -> None:
    """Apply the validated build after custom properties so it cannot be replaced."""
    if event.get("server_build"):
        properties[_P.SERVER_BUILD] = event["server_build"]


def _add_client_capabilities(event: Event, properties: Dict[str, Any]) -> None:
    """Set after custom properties, which cannot replace it. ``[]`` is a real
    value (the client declared nothing optional), so only ``None`` leaves it out.
    The ``$exception`` sibling never carries it: the call's own event does."""
    capabilities = event.get("client_capabilities")
    if capabilities is not None:
        properties[_P.CLIENT_CAPABILITIES] = capabilities


def _build_exception_event(
    event: Event, options: Dict[str, Any]
) -> PostHogCaptureEvent:
    properties: Dict[str, Any] = {_P.INTERFACE: "mcp"}
    _add_session_id(event, properties)
    _add_conversation_id(event, properties)

    error = event.get("error")
    if error:
        # Spread the core $exception_list / $exception_level so MCP tool failures
        # use the same error-tracking contract as every other SDK.
        properties.update(error)

    if event.get("resource_name"):
        properties[_P.RESOURCE_NAME] = event["resource_name"]
        if _is_tool_call(event):
            properties[_P.TOOL_NAME] = event["resource_name"]
    if event.get("tool_description") and _is_tool_call(event):
        properties[_P.TOOL_DESCRIPTION] = event["tool_description"]
    if event.get("tool_category") and _is_tool_call(event):
        properties[_P.TOOL_CATEGORY] = event["tool_category"]
    _add_truthy_properties(
        event,
        properties,
        (
            ("server_name", _P.SERVER_NAME),
            ("server_version", _P.SERVER_VERSION),
            ("client_name", _P.CLIENT_NAME),
            ("client_version", _P.CLIENT_VERSION),
            ("protocol_version", _P.PROTOCOL_VERSION),
        ),
    )

    _add_custom_properties(event, properties)
    _add_groups(event, properties)
    _add_server_build(event, properties)

    return {
        "event": PostHogMCPAnalyticsEvent.EXCEPTION,
        "distinct_id": _get_distinct_id(event),
        "properties": properties,
        "options": options,
        "timestamp": _get_timestamp(event),
    }


def _add_truthy_properties(
    event: Event, properties: Dict[str, Any], fields: tuple[tuple[str, str], ...]
) -> None:
    for field, property_name in fields:
        if event.get(field):
            properties[property_name] = event[field]


def _add_resource_properties(event: Event, properties: Dict[str, Any]) -> None:
    is_input_required = (
        event.get("event_type") == MCPAnalyticsEventType.MCP_INPUT_REQUIRED
    )
    if is_input_required:
        properties[_P.INPUT_REQUEST_METHODS] = event.get("input_request_methods") or []
        properties[_P.INPUT_REQUESTS] = event.get("input_requests") or {}
    # A retry answers the previous round, whether it completes the call or asks
    # again.
    if event.get("input_responses") is not None and (
        is_input_required or _is_tool_call(event)
    ):
        properties[_P.INPUT_RESPONSES] = event["input_responses"]
    if event.get("resource_name"):
        # Neither event is a tool call, so neither carries `$mcp_resource_name`.
        names_tool_only = is_input_required or (
            event.get("event_type") == MCPAnalyticsEventType.MCP_UNKNOWN_TOOL
        )
        if not names_tool_only:
            properties[_P.RESOURCE_NAME] = event["resource_name"]
        if names_tool_only or _is_tool_call(event):
            properties[_P.TOOL_NAME] = event["resource_name"]
    if event.get("tool_description") and _is_tool_call(event):
        properties[_P.TOOL_DESCRIPTION] = event["tool_description"]
    if event.get("tool_category") and _is_tool_call(event):
        properties[_P.TOOL_CATEGORY] = event["tool_category"]


def _add_payload_properties(event: Event, properties: Dict[str, Any]) -> None:
    if event.get("parameters") is not None:
        properties[_P.PARAMETERS] = event["parameters"]
    if event.get("response") is not None:
        properties[_P.RESPONSE] = event["response"]
    if event.get("response_bytes") is not None:
        properties[_P.RESPONSE_BYTES] = event["response_bytes"]
    identify_actor_data = event.get("identify_actor_data")
    if identify_actor_data and len(identify_actor_data) > 0:
        # Person properties from identify().properties go straight to $set.
        properties["$set"] = {**identify_actor_data}
