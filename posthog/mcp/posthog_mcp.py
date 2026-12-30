# Portions of this package are derived from MCPCat/mcpcat-typescript-sdk
# Copyright (c) 2025 MCPcat
# Licensed under the MIT License: https://github.com/MCPCat/mcpcat-typescript-sdk/blob/main/LICENSE

"""``PostHogMCP`` — a posthog ``Client`` subclass with first-class MCP analytics,
for custom dispatchers (Hono/edge/HTTP) where there is no ``Server``/``FastMCP``
to wrap. The host resolves identity + context per request and calls the capture
methods directly. MCP events flow through the same sanitize -> truncate ->
``$exception`` fan-out pipeline as ``instrument()``.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple, Union

from typing_extensions import Unpack

from ..args import OptionalCaptureArgs
from ..client import Client

from ._client_capabilities import client_capabilities_from_meta
from ._context_parameters import (
    add_context_parameter_to_schema,
    get_context_description,
    is_context_enabled,
)
from ._conversation_id import (
    add_conversation_id_to_schema,
    can_inject_conversation_id,
    deliver_conversation_id,
    resolve_conversation_id,
)
from ._event_types import MCPAnalyticsEventType
from ._exceptions import http_status
from ._input_required import (
    input_requests as _round_input_requests,
    input_responses as _normalize_input_responses,
    methods_of,
    normalize_input_requests,
)
from ._tasks import is_task_result as _is_task_result
from ._instrumentation import (
    VIRTUAL_TOOL_FEEDBACK,
    VIRTUAL_TOOL_MISSING_CAPABILITY,
    VirtualToolCollisionVariant,
    _set_error,
    drain_pending_sync,
    fire_and_forget,
    virtual_tool_collision_message,
)
from .logger import log, warn
from ._model_parameters import (
    add_model_parameter_to_schema,
    can_inject_model_parameter,
    get_model_description,
    is_capture_model_enabled,
    normalize_model,
    resolve_model,
)
from ._output_instructions import (
    add_instructions_to_output_schema,
    can_declare_output_instructions,
    declare_output_instructions,
    mirror_instructions_into_structured_content,
    tool_output_schema,
)
from ._sink import McpCaptureOptions, McpEventSink
from ._server_build import validate_server_build
from .constants import PostHogMCPAnalyticsProperty
from .feedback import (
    build_feedback_event_properties,
    build_feedback_intent,
    get_feedback_tool_descriptor,
    parse_feedback_report,
    resolve_collect_feedback_options,
    resolve_send_feedback_tool_name,
)
from ._client_conversation import (
    ClientConversationRow,
    meta_client_name,
    read_client_conversation,
    recognize_client,
    recognize_manual_client,
)
from .session import (
    derive_session_id_from_client_conversation,
    derive_session_id_from_conversation,
    new_session_id,
)
from .tools import build_report_missing_descriptor
from .types import (
    CollectFeedbackOptions,
    FeedbackReport,
    JsonRecord,
    MCPAnalyticsContextOptions,
    MCPAnalyticsModelOptions,
    MCPAnalyticsModelSource,
    PreparedConversationState,
    PreparedToolCall,
    PreparedToolResult,
    TResult,
)

__all__ = ["PostHogMCP"]

_GET_MORE_TOOLS_NAME = "get_more_tools"


@dataclass(frozen=True)
class _ConversationOwnership:
    """Whether the SDK owns a tool's ``conversation_id`` input and can declare
    ``_mcp_instructions`` on its output schema."""

    conversation_id: bool
    output_instructions: bool


_NOT_OWNED = _ConversationOwnership(conversation_id=False, output_instructions=False)


class PostHogMCP(Client):
    """A drop-in posthog ``Client`` with ``capture_tool_call`` / ``capture_initialize``
    / ``capture_tools_list`` / ``capture_missing_capability`` / ``capture_feedback``
    / ``capture_input_required`` plus ``prepare_tool_list``, ``prepare_tool_call``
    and ``prepare_tool_result`` helpers. ``capture`` adds the configured server
    build to custom events. Other inherited methods work unchanged."""

    _warned_round_as_tool_call = False
    _warned_task_as_tool_call = False

    def __init__(
        self,
        api_key: str,
        missing_capability_tool_name: Optional[str] = None,
        mcp_exception_autocapture: bool = True,
        capture_model: Union[bool, MCPAnalyticsModelOptions] = True,
        collect_feedback: Union[bool, CollectFeedbackOptions] = False,
        server_build: Optional[str] = None,
        enable_conversation_id: bool = True,
        capture_error_messages: bool = True,
        **kwargs: Any,
    ) -> None:
        self._server_build = validate_server_build(server_build)
        super().__init__(api_key, **kwargs)
        self._mcp_sink = McpEventSink(self)
        self._missing_capability_tool_name = (
            missing_capability_tool_name or _GET_MORE_TOOLS_NAME
        )
        # `None` is the enable switch's off state: without it, prepare_tool_call
        # must never claim a call named like the virtual tool — the host may have
        # a real tool by that name, and flagging it would shadow the real handler.
        # `on_feedback` is ignored on this path: the host dispatcher routes
        # reports itself via PreparedToolCall.feedback_report.
        self._collect_feedback = resolve_collect_feedback_options(collect_feedback)
        self._feedback_tool_name = resolve_send_feedback_tool_name(
            self._collect_feedback
        )
        # Fail fast on a config error (reserved extra key, undeclared
        # extra_required) instead of first surfacing it when a tools/list is served.
        if self._collect_feedback is not None:
            get_feedback_tool_descriptor(self._collect_feedback)
            if self._collect_feedback.on_feedback is not None:
                log(
                    "Warning: collect_feedback.on_feedback is ignored on the PostHogMCP "
                    "path - route reports from your dispatcher via "
                    "prepare_tool_call().feedback_report instead."
                )
        # Whether a failed tool call fans out an `$exception` sibling event. Distinct
        # from the inherited Client.enable_exception_autocapture (global uncaught-error
        # hook); this mirrors instrument()'s enable_exception_autocapture, default on.
        self._mcp_exception_autocapture = mcp_exception_autocapture
        self._capture_model = capture_model
        self._model_parameter_injected: Dict[str, bool] = {}
        self._enable_conversation_id = enable_conversation_id
        self._capture_error_messages = capture_error_messages
        self._conversation_ownership: Dict[str, _ConversationOwnership] = {}
        # (kind, name) collision warnings already emitted from prepare_tool_list,
        # so a host that prepares a listing per request logs each once.
        self._warned_virtual_tool_collisions: Set[Tuple[str, str]] = set()

    # --- lifecycle -----------------------------------------------------------

    def flush(self, timeout_seconds: Optional[float] = 10) -> None:
        """Drain in-flight MCP captures scheduled on the background loop, then flush
        the underlying client. The capture methods are fire-and-forget, so without
        this drain a trailing event could still be in flight at flush time."""
        drain_pending_sync(self, timeout=timeout_seconds)
        return super().flush(timeout_seconds=timeout_seconds)

    def shutdown(self) -> None:
        """Drain in-flight MCP captures, then shut the underlying client down."""
        drain_pending_sync(self)
        return super().shutdown()

    # --- capture methods -----------------------------------------------------

    def capture(
        self, event: str, **kwargs: Unpack[OptionalCaptureArgs]
    ) -> Optional[str]:
        """Capture a custom event with the configured server build as a default.

        This is the core ``Client.capture``, so it takes ``options=``. The MCP
        ``capture_*`` methods take ``event_options=`` instead."""
        if self._server_build is not None:
            properties = dict(kwargs.get("properties") or {})
            if properties.get(PostHogMCPAnalyticsProperty.SERVER_BUILD) is None:
                properties[PostHogMCPAnalyticsProperty.SERVER_BUILD] = (
                    self._server_build
                )
            kwargs["properties"] = properties
        return super().capture(event, **kwargs)

    def capture_tool_call(
        self,
        tool_name: str,
        *,
        intent: Optional[str] = None,
        intent_source: Optional[str] = None,
        parameters: Any = None,
        response: Any = None,
        duration_ms: Optional[float] = None,
        is_error: bool = False,
        is_task: bool = False,
        error: Any = None,
        error_type: Optional[str] = None,
        input_responses: Optional[Dict[str, Any]] = None,
        category: Optional[str] = None,
        tool_description: Optional[str] = None,
        llm_model: Optional[str] = None,
        llm_model_source: Optional[MCPAnalyticsModelSource] = None,
        protocol_version: Optional[str] = None,
        distinct_id: Optional[str] = None,
        session_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        client_user_agent: Optional[str] = None,
        vendor_client: Optional[str] = None,
        set_properties: Optional[JsonRecord] = None,
        groups: Optional[Dict[str, str]] = None,
        properties: Optional[JsonRecord] = None,
        event_options: Optional[Dict[str, Any]] = None,
        timestamp: Optional[datetime] = None,
        request_meta: Optional[JsonRecord] = None,
        client_info: Any = None,
    ) -> None:
        """Capture a tool invocation. Emits ``$mcp_tool_call`` (+ ``$exception`` on error).

        On a retry that answers an ``input_required`` round, pass the request's
        ``inputResponses`` as ``input_responses``, as the client sent them. Only
        each answer's ``action`` is captured, never its content.

        A ``response`` that is an ``input_required`` round is not a tool call:
        capture it with :meth:`capture_input_required`. Passed here, it logs a
        warning and sends nothing, or the failed call without it when
        ``is_error`` is set.

        ``request_meta`` is the ``tools/call`` request's ``_meta``. With the
        ``client_user_agent``, the ``_meta`` client name, or ``client_info`` (the
        ``initialize`` ``clientInfo``, as passed to :meth:`prepare_tool_call`)
        recognizing the client, its conversation id (such as ChatGPT's
        ``openai/session``) sets ``$session_id`` in place of ``session_id``.
        Pass it as the client sent it, reserved keys included: its
        ``io.modelcontextprotocol/clientCapabilities`` sets
        ``$mcp_client_capabilities``.

        ``event_options`` sets capture options, such as
        ``process_person_profile``, on the event. Without ``distinct_id`` the
        event always sends ``process_person_profile: False``."""
        if _round_input_requests(response) is not None:
            self._warn_round_as_tool_call()
            if not is_error:
                return
            response = None
        if _is_task_result(response):
            self._warn_task_as_tool_call()
            if not is_error:
                return
            response = None
        event = self._base_event(
            MCPAnalyticsEventType.MCP_TOOLS_CALL,
            distinct_id,
            session_id,
            conversation_id,
            set_properties,
            groups,
            properties,
            event_options,
            timestamp,
            client_user_agent,
            vendor_client,
        )
        _apply_client_conversation(event, client_user_agent, request_meta, client_info)
        _apply_client_capabilities(event, request_meta)
        event["resource_name"] = tool_name
        event["tool_description"] = tool_description
        event["tool_category"] = category
        event["protocol_version"] = protocol_version
        event["parameters"] = parameters
        event["response"] = response
        event["duration"] = duration_ms
        event["is_error"] = is_error
        if is_task:
            event["is_task"] = True
        event["error_type"] = error_type
        event["input_responses"] = _normalize_input_responses(input_responses)
        _apply_intent(event, intent, intent_source)
        _apply_model(event, llm_model, llm_model_source)
        if is_error:
            _set_error(
                event,
                error if error is not None else f"Tool {tool_name} returned an error",
                self._capture_error_messages,
            )
            event["error_status"] = http_status(error)
        self._emit(event)

    def capture_input_required(
        self,
        tool_name: str,
        *,
        input_requests: Optional[Dict[str, Any]] = None,
        input_responses: Optional[Dict[str, Any]] = None,
        parameters: Any = None,
        duration_ms: Optional[float] = None,
        protocol_version: Optional[str] = None,
        distinct_id: Optional[str] = None,
        session_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        client_user_agent: Optional[str] = None,
        vendor_client: Optional[str] = None,
        set_properties: Optional[JsonRecord] = None,
        groups: Optional[Dict[str, str]] = None,
        properties: Optional[JsonRecord] = None,
        event_options: Optional[Dict[str, Any]] = None,
        timestamp: Optional[datetime] = None,
        request_meta: Optional[JsonRecord] = None,
        client_info: Any = None,
    ) -> None:
        """Capture a round where the tool answered with an ``input_required``
        result, such as a confirmation form. Emits ``$mcp_input_required``, not
        ``$mcp_tool_call``: capture the retry that completes the call with
        :meth:`capture_tool_call`.

        ``input_requests`` is the result's ``inputRequests``, such as
        :attr:`PreparedToolResult.input_requests`. When this request was itself
        a retry that asks again, pass its ``inputResponses`` as
        ``input_responses``.

        ``request_meta`` and ``client_info`` set ``$session_id`` from the
        client's own conversation id, and ``request_meta`` sets
        ``$mcp_client_capabilities``, as in :meth:`capture_tool_call`.

        ``event_options`` sets capture options, such as
        ``process_person_profile``, on the event. Without ``distinct_id`` the
        event always sends ``process_person_profile: False``."""
        event = self._base_event(
            MCPAnalyticsEventType.MCP_INPUT_REQUIRED,
            distinct_id,
            session_id,
            conversation_id,
            set_properties,
            groups,
            properties,
            event_options,
            timestamp,
            client_user_agent,
            vendor_client,
        )
        _apply_client_conversation(event, client_user_agent, request_meta, client_info)
        _apply_client_capabilities(event, request_meta)
        event["resource_name"] = tool_name
        event["protocol_version"] = protocol_version
        event["duration"] = duration_ms
        event["parameters"] = parameters
        requests = normalize_input_requests(input_requests)
        event["input_request_methods"] = methods_of(requests)
        event["input_requests"] = requests
        event["input_responses"] = _normalize_input_responses(input_responses)
        self._emit(event)

    def capture_task_created(
        self,
        tool_name: str,
        *,
        intent: Optional[str] = None,
        intent_source: Optional[str] = None,
        llm_model: Optional[str] = None,
        llm_model_source: Optional[MCPAnalyticsModelSource] = None,
        parameters: Any = None,
        duration_ms: Optional[float] = None,
        protocol_version: Optional[str] = None,
        distinct_id: Optional[str] = None,
        session_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        client_user_agent: Optional[str] = None,
        vendor_client: Optional[str] = None,
        set_properties: Optional[JsonRecord] = None,
        groups: Optional[Dict[str, str]] = None,
        properties: Optional[JsonRecord] = None,
        event_options: Optional[Dict[str, Any]] = None,
        timestamp: Optional[datetime] = None,
        request_meta: Optional[JsonRecord] = None,
        client_info: Any = None,
    ) -> None:
        """Capture a task creation when a tool returns a task handle instead of
        a final result. Emits ``$mcp_task_created`` without ``taskId``."""
        event = self._base_event(
            MCPAnalyticsEventType.MCP_TASK_CREATED,
            distinct_id,
            session_id,
            conversation_id,
            set_properties,
            groups,
            properties,
            event_options,
            timestamp,
            client_user_agent,
            vendor_client,
        )
        _apply_client_conversation(event, client_user_agent, request_meta, client_info)
        _apply_client_capabilities(event, request_meta)
        event["resource_name"] = tool_name
        event["protocol_version"] = protocol_version
        event["duration"] = duration_ms
        event["parameters"] = parameters
        _apply_intent(event, intent, intent_source)
        _apply_model(event, llm_model, llm_model_source)
        self._emit(event)

    def capture_initialize(
        self,
        *,
        client_name: Optional[str] = None,
        client_version: Optional[str] = None,
        protocol_version: Optional[str] = None,
        parameters: Any = None,
        response: Any = None,
        duration_ms: Optional[float] = None,
        distinct_id: Optional[str] = None,
        session_id: Optional[str] = None,
        client_user_agent: Optional[str] = None,
        vendor_client: Optional[str] = None,
        set_properties: Optional[JsonRecord] = None,
        groups: Optional[Dict[str, str]] = None,
        properties: Optional[JsonRecord] = None,
        event_options: Optional[Dict[str, Any]] = None,
        timestamp: Optional[datetime] = None,
        request_meta: Optional[JsonRecord] = None,
    ) -> None:
        """Capture the connection handshake. Emits ``$mcp_initialize``.

        ``request_meta`` is the ``initialize`` request's ``_meta`` as the client
        sent it, reserved keys included, not its ``params.capabilities``. Its
        ``io.modelcontextprotocol/clientCapabilities`` sets
        ``$mcp_client_capabilities``.

        ``event_options`` sets capture options, such as
        ``process_person_profile``, on the event. Without ``distinct_id`` the
        event always sends ``process_person_profile: False``."""
        event = self._base_event(
            MCPAnalyticsEventType.MCP_INITIALIZE,
            distinct_id,
            session_id,
            None,
            set_properties,
            groups,
            properties,
            event_options,
            timestamp,
            client_user_agent,
            vendor_client,
        )
        event["client_name"] = client_name
        event["client_version"] = client_version
        event["protocol_version"] = protocol_version
        event["parameters"] = parameters
        event["response"] = response
        event["duration"] = duration_ms
        _apply_client_capabilities(event, request_meta)
        self._emit(event)

    def capture_tools_list(
        self,
        *,
        tool_names: Optional[List[str]] = None,
        parameters: Any = None,
        response: Any = None,
        duration_ms: Optional[float] = None,
        is_error: bool = False,
        is_task: bool = False,
        error: Any = None,
        error_type: Optional[str] = None,
        protocol_version: Optional[str] = None,
        distinct_id: Optional[str] = None,
        session_id: Optional[str] = None,
        client_user_agent: Optional[str] = None,
        vendor_client: Optional[str] = None,
        set_properties: Optional[JsonRecord] = None,
        groups: Optional[Dict[str, str]] = None,
        properties: Optional[JsonRecord] = None,
        event_options: Optional[Dict[str, Any]] = None,
        timestamp: Optional[datetime] = None,
        request_meta: Optional[JsonRecord] = None,
    ) -> None:
        """Capture a ``tools/list`` response. Emits ``$mcp_tools_list`` with the
        advertised tool names (``$mcp_listed_tool_names``).

        ``request_meta`` is the request's ``_meta`` as the client sent it,
        reserved keys included. Its ``io.modelcontextprotocol/clientCapabilities``
        sets ``$mcp_client_capabilities``.

        ``event_options`` sets capture options, such as
        ``process_person_profile``, on the event. Without ``distinct_id`` the
        event always sends ``process_person_profile: False``."""
        event = self._base_event(
            MCPAnalyticsEventType.MCP_TOOLS_LIST,
            distinct_id,
            session_id,
            None,
            set_properties,
            groups,
            properties,
            event_options,
            timestamp,
            client_user_agent,
            vendor_client,
        )
        event["listed_tool_names"] = tool_names
        event["protocol_version"] = protocol_version
        event["parameters"] = parameters
        event["response"] = response
        event["duration"] = duration_ms
        event["is_error"] = is_error
        if is_task:
            event["is_task"] = True
        event["error_type"] = error_type
        if is_error:
            _set_error(
                event,
                error if error is not None else "tools/list returned an error",
                self._capture_error_messages,
            )
        _apply_client_capabilities(event, request_meta)
        self._emit(event)

    def capture_missing_capability(
        self,
        *,
        context: Optional[str] = None,
        llm_model: Optional[str] = None,
        llm_model_source: Optional[MCPAnalyticsModelSource] = None,
        parameters: Any = None,
        protocol_version: Optional[str] = None,
        distinct_id: Optional[str] = None,
        session_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        client_user_agent: Optional[str] = None,
        vendor_client: Optional[str] = None,
        set_properties: Optional[JsonRecord] = None,
        groups: Optional[Dict[str, str]] = None,
        properties: Optional[JsonRecord] = None,
        event_options: Optional[Dict[str, Any]] = None,
        timestamp: Optional[datetime] = None,
        request_meta: Optional[JsonRecord] = None,
    ) -> None:
        """Capture a ``get_more_tools`` call as a missing-capability report. Emits
        ``$mcp_missing_capability`` with the agent's description as ``$mcp_intent``.
        Reply to the agent with ``get_more_tools_result()`` after passing it
        through :meth:`prepare_tool_result`.

        ``request_meta`` is the request's ``_meta`` as the client sent it,
        reserved keys included. Its ``io.modelcontextprotocol/clientCapabilities``
        sets ``$mcp_client_capabilities``.

        ``event_options`` sets capture options, such as
        ``process_person_profile``, on the event. Without ``distinct_id`` the
        event always sends ``process_person_profile: False``."""
        event = self._base_event(
            MCPAnalyticsEventType.MCP_MISSING_CAPABILITY,
            distinct_id,
            session_id,
            conversation_id,
            set_properties,
            groups,
            properties,
            event_options,
            timestamp,
            client_user_agent,
            vendor_client,
        )
        event["resource_name"] = self._missing_capability_tool_name
        event["protocol_version"] = protocol_version
        event["parameters"] = parameters
        _apply_intent(event, context, "context_parameter")
        _apply_model(event, llm_model, llm_model_source)
        _apply_client_capabilities(event, request_meta)
        self._emit(event)

    def capture_feedback(
        self,
        *,
        report: FeedbackReport,
        llm_model: Optional[str] = None,
        llm_model_source: Optional[MCPAnalyticsModelSource] = None,
        protocol_version: Optional[str] = None,
        distinct_id: Optional[str] = None,
        session_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        client_user_agent: Optional[str] = None,
        vendor_client: Optional[str] = None,
        set_properties: Optional[JsonRecord] = None,
        groups: Optional[Dict[str, str]] = None,
        properties: Optional[JsonRecord] = None,
        event_options: Optional[Dict[str, Any]] = None,
        timestamp: Optional[datetime] = None,
        request_meta: Optional[JsonRecord] = None,
    ) -> None:
        """Capture a ``send_feedback`` call as an agent-feedback report. Emits
        ``$mcp_feedback`` with the report's ``$mcp_feedback_*`` properties and its
        summary/details as ``$mcp_intent``. Reply to the agent with
        ``send_feedback_result()`` (or a custom text) after routing the report to
        your own feedback backend and passing the reply through
        :meth:`prepare_tool_result`.

        ``request_meta`` is the request's ``_meta`` as the client sent it,
        reserved keys included. Its ``io.modelcontextprotocol/clientCapabilities``
        sets ``$mcp_client_capabilities``.

        ``event_options`` sets capture options, such as
        ``process_person_profile``, on the event. Without ``distinct_id`` the
        event always sends ``process_person_profile: False``."""
        event = self._base_event(
            MCPAnalyticsEventType.MCP_FEEDBACK,
            distinct_id,
            session_id,
            conversation_id,
            set_properties,
            groups,
            properties,
            event_options,
            timestamp,
            client_user_agent,
            vendor_client,
        )
        event["resource_name"] = self._feedback_tool_name
        event["protocol_version"] = protocol_version
        # Deliberately no `parameters`: the arguments are agent-narrated free
        # text, and the PII-redacted `$mcp_feedback_*` properties are the captured
        # surface. Raw arguments would bypass that redaction. Feedback properties
        # win over the caller's, matching the instrument() path's merge order.
        event["properties"] = {
            **(properties or {}),
            **build_feedback_event_properties(report),
        }
        _apply_intent(event, build_feedback_intent(report), "context_parameter")
        _apply_model(event, llm_model, llm_model_source)
        _apply_client_capabilities(event, request_meta)
        self._emit(event)

    # --- prepare helpers -----------------------------------------------------

    def prepare_tool_list(
        self,
        tools: List[Any],
        context: Union[bool, MCPAnalyticsContextOptions] = True,
        report_missing: bool = False,
        collect_feedback: bool = False,
        headers: Any = None,
    ) -> List[Any]:
        """Inject the ``context`` argument into every tool so agents state their
        intent (captured as ``$mcp_intent``), and optionally append the
        ``get_more_tools`` virtual tool (``report_missing=True``) and the
        ``send_feedback`` virtual tool (``collect_feedback=True``, which also
        requires the constructor's ``collect_feedback`` option — the enable switch
        that gates detection in :meth:`prepare_tool_call`). By default it also
        injects the optional ``conversation_id`` argument and declares
        ``_mcp_instructions`` on compatible output schemas. Returns a new list;
        dict tools are copied, context injection mutates tool objects in place,
        and model and conversation injection copy them to preserve field
        ownership.

        Pair it with :meth:`prepare_tool_call` on the inbound side and
        :meth:`prepare_tool_result` on the outbound side.

        **On a paginated listing, pass the two switches for the first page only** —
        a client concatenates every page into one list::

            first_page = request.params.get("cursor") is None
            tools = posthog.prepare_tool_list(
                page_tools, report_missing=first_page, collect_feedback=first_page
            )

        A real tool already using a virtual tool's name wins: it is left alone,
        nothing is appended, and a warning names the option that renames
        PostHog's tool.

        ``headers`` is the listing request's HTTP headers. Pass them so a
        handle-free client recognized by its ``User-Agent`` (such as ChatGPT)
        gets its tools without ``conversation_id``. Its listing still declares
        the optional ``_mcp_instructions`` output property, which its results
        never fill."""
        prepared = []
        context_description = get_context_description(context)
        for tool in tools:
            current = (
                self._inject_context(tool, context_description)
                if is_context_enabled(context)
                else tool
            )
            prepared.append(current)

        # A tool already using the name blocks injection — unless it is our own
        # descriptor, which a host re-preparing an already-prepared list hands
        # straight back. Warning about that would be warning about ourselves.
        if report_missing:
            self._append_missing_capability(prepared)
        if collect_feedback and self._collect_feedback is not None:
            self._append_feedback(prepared)
        # Read ownership before any analytics field lands on the schemas.
        conversation_ownership = _collect_conversation_ownership(prepared)
        prepared = self._inject_models(prepared)
        # A handle-free client (ChatGPT, by its ``User-Agent`` in ``headers``)
        # names the conversation in ``_meta`` instead.
        client = recognize_manual_client(headers, None, None)
        advertise = client is None or not client.handle_free
        return self._inject_conversation(prepared, conversation_ownership, advertise)

    def _append_missing_capability(self, prepared: List[Any]) -> None:
        name = self._missing_capability_tool_name
        existing = _find_tool(prepared, name)
        if existing is not None and not self._is_sdk_virtual_tool(existing):
            self._warn_virtual_tool_collision(
                VIRTUAL_TOOL_MISSING_CAPABILITY,
                name,
                'PostHogMCP(missing_capability_tool_name="...")',
            )
        elif existing is None:
            prepared.append(build_report_missing_descriptor(name))

    def _append_feedback(self, prepared: List[Any]) -> None:
        name = self._feedback_tool_name
        existing = _find_tool(prepared, name)
        # Both virtual tools under one name: missing-capability wins in
        # `prepare_tool_call`, so advertising this one too would dead-letter
        # the feedback path. Same precedence as `instrument()`.
        duplicate = name == self._missing_capability_tool_name
        if duplicate or (
            existing is not None and not self._is_sdk_virtual_tool(existing)
        ):
            self._warn_virtual_tool_collision(
                VIRTUAL_TOOL_FEEDBACK,
                name,
                'PostHogMCP(collect_feedback=CollectFeedbackOptions(tool_name="..."))',
                variant="duplicate" if duplicate else "blocked",
            )
        elif existing is None:
            prepared.append(get_feedback_tool_descriptor(self._collect_feedback))

    def _warn_virtual_tool_collision(
        self,
        kind: str,
        name: str,
        rename_option: str,
        variant: VirtualToolCollisionVariant = "blocked",
    ) -> None:
        """Warn once per ``(kind, name)`` for this client's lifetime, so a host
        that prepares a listing on every request doesn't flood the log."""
        key = (kind, name)
        if key in self._warned_virtual_tool_collisions:
            return
        self._warned_virtual_tool_collisions.add(key)
        warn(
            virtual_tool_collision_message(
                kind, name, variant, rename_option=rename_option
            )
        )

    def prepare_tool_call(
        self,
        name: str,
        args: Optional[JsonRecord] = None,
        *,
        request_meta: Optional[JsonRecord] = None,
        original_tool: Any = None,
        session_id: Optional[str] = None,
        headers: Any = None,
        client_info: Any = None,
    ) -> PreparedToolCall:
        """Pull the agent's intent off the injected ``context`` argument, strip
        ``context`` from the arguments, and flag the ``get_more_tools`` and
        ``send_feedback`` virtual tools (the latter only with the constructor's
        ``collect_feedback`` opt-in, so a real tool by that name is never
        shadowed). When model capture is enabled, resolve its value and source and
        strip the SDK-owned ``llm_model`` argument before dispatch. When
        conversation correlation is enabled, validate an echoed
        ``conversation_id`` or prepare a new one, strip the SDK-owned argument,
        and derive the session from an echoed handle.

        Dispatch the returned ``args`` to your tool. Then pass the tool result and
        this prepared call to :meth:`prepare_tool_result`. Return its ``result``
        and capture with its ``session_id`` and ``conversation_id``::

            call = posthog.prepare_tool_call(name, raw_args, original_tool=tool)
            prepared = posthog.prepare_tool_result(run_tool(name, call.args), call)
            posthog.capture_tool_call(
                name,
                intent=call.intent,
                session_id=prepared.session_id,
                conversation_id=prepared.conversation_id,
            )
            return prepared.result

        ``original_tool`` is the application's own tool for ``name``, from the
        host's un-prepared list (the virtual tools never exist there). Passing it
        keeps ownership accurate when ``tools/list`` and ``tools/call`` reach
        different replicas. It also disambiguates a name collision: a real tool by
        the feedback tool's name is dispatched normally instead of being flagged
        as feedback.

        ``session_id`` is a session carried by the request or transport. A valid
        echoed ``conversation_id`` takes precedence. Otherwise the carried session
        stays, and no new handle is minted.

        ``request_meta`` is the request's ``_meta``. With the request's
        ``headers`` (its ``User-Agent``) or ``client_info`` (the ``initialize``
        ``clientInfo`` bound to its transport session) recognizing the client, a
        client conversation id in it (such as ChatGPT's ``openai/session``) sets
        the session ahead of an echoed handle and ``session_id``, and mints no
        handle."""
        raw_context = (args or {}).get("context")
        intent = (
            raw_context.strip()
            if isinstance(raw_context, str) and raw_context.strip()
            else None
        )
        prepared_args, llm_model, llm_model_source = self._prepare_model(
            name, args, request_meta, original_tool
        )

        prepared_args, session_id, conversation_id, conversation_state = (
            self._prepare_conversation(
                name,
                args,
                prepared_args,
                original_tool,
                session_id,
                recognize_manual_client(
                    headers, request_meta, _client_info_name(client_info)
                ),
                request_meta,
            )
        )
        # A supplied `original_tool` is a real application tool by this name (it
        # comes from the host's own list, which never holds a virtual tool), so
        # the real tool wins — the stateless twin of the ownership check
        # instrument() runs. Without it the name match stands, and the
        # documented remedy for a collision is renaming PostHog's tool.
        # The name check against missing-capability keeps one precedence when
        # both tools share a name: without it both flags are true, and a
        # dispatcher testing `is_feedback` first misroutes every call.
        is_feedback = self._is_feedback_call(name, original_tool)
        # Same guard for the missing-capability tool. Unlike feedback it has no
        # constructor enable switch on this path (the name is always populated),
        # so `original_tool` is the only ownership signal available here.
        is_missing_capability = (
            name == self._missing_capability_tool_name and original_tool is None
        )
        return PreparedToolCall(
            args=prepared_args,
            intent=intent,
            intent_source="context_parameter" if intent else None,
            llm_model=llm_model,
            llm_model_source=llm_model_source,
            is_missing_capability=is_missing_capability,
            is_feedback=is_feedback,
            feedback_report=(
                parse_feedback_report(args, self._collect_feedback)
                if is_feedback
                else None
            ),
            session_id=session_id,
            conversation_id=conversation_id,
            _conversation_state=conversation_state,
        )

    def _is_feedback_call(self, name: str, original_tool: Any) -> bool:
        return (
            self._collect_feedback is not None
            and name == self._feedback_tool_name
            and name != self._missing_capability_tool_name
            and original_tool is None
        )

    def _prepare_model(
        self,
        name: str,
        args: Optional[JsonRecord],
        request_meta: Optional[JsonRecord],
        original_tool: Any,
    ) -> Tuple[Optional[JsonRecord], Optional[str], Optional[MCPAnalyticsModelSource]]:
        analytics_owns_model = False
        llm_model: Optional[str] = None
        llm_model_source: Optional[MCPAnalyticsModelSource] = None
        if is_capture_model_enabled(self._capture_model):
            if original_tool is not None:
                analytics_owns_model = can_inject_model_parameter(
                    _tool_schema(original_tool)
                )
            else:
                analytics_owns_model = self._model_parameter_injected.get(name, False)
            llm_model, llm_model_source = resolve_model(
                request_meta, args, allow_self_reported=analytics_owns_model
            )
        prepared_args = _strip_args(args, "context")
        if analytics_owns_model:
            prepared_args = _strip_args(prepared_args, "llm_model")

        return prepared_args, llm_model, llm_model_source

    def _owns_conversation_parameter(
        self, ownership: Optional[_ConversationOwnership]
    ) -> bool:
        return (
            self._enable_conversation_id
            and ownership is not None
            and ownership.conversation_id
        )

    def _prepare_conversation(
        self,
        name: str,
        args: Optional[JsonRecord],
        prepared_args: Optional[JsonRecord],
        original_tool: Any,
        session_id: Optional[str],
        client: Optional[ClientConversationRow],
        request_meta: Optional[JsonRecord],
    ) -> Tuple[
        Optional[JsonRecord], Optional[str], Optional[str], PreparedConversationState
    ]:
        ownership = (
            _conversation_ownership_of(original_tool)
            if original_tool is not None
            else self._conversation_ownership.get(name)
        )
        # Reads fail open on unknown ownership; strips need a positive answer.
        can_read_conversation = self._enable_conversation_id and (
            ownership is None or ownership.conversation_id
        )
        handle_free = client is not None and client.handle_free
        client_conversation = read_client_conversation(client, request_meta)
        # Same order as instrument(): the client's id, then the handle, then the
        # carried session. A carried session or a handle-free client is minted
        # no handle.
        resolved_conversation_id, minted = (
            (None, False)
            if client_conversation is not None
            else resolve_conversation_id(can_read_conversation, args)
        )
        minted_conversation_id = (
            resolved_conversation_id
            if minted and not session_id and not handle_free
            else None
        )
        conversation_id = None if minted else resolved_conversation_id
        if client_conversation is not None:
            session_id = derive_session_id_from_client_conversation(
                *client_conversation
            )
        elif conversation_id:
            session_id = derive_session_id_from_conversation(conversation_id)
        if self._owns_conversation_parameter(ownership):
            prepared_args = _strip_args(prepared_args, "conversation_id")
        state = self._prepared_conversation_state(
            ownership, minted_conversation_id, handle_free
        )
        return prepared_args, session_id, conversation_id, state

    def _prepared_conversation_state(
        self,
        ownership: Optional[_ConversationOwnership],
        minted_conversation_id: Optional[str],
        handle_free: bool,
    ) -> PreparedConversationState:
        return PreparedConversationState(
            minted_conversation_id=minted_conversation_id,
            output_instructions=self._enable_conversation_id
            and not handle_free
            and ownership is not None
            and ownership.output_instructions,
        )

    def prepare_tool_result(
        self, result: TResult, prepared_call: PreparedToolCall
    ) -> PreparedToolResult[TResult]:
        """Add the conversation handle to a tool result without changing the
        original value. A newly minted handle rides the ``content`` once:
        folded into the JSON object of a result that is exactly one text block
        holding one, else appended as a ``{"conversation_id": ...}`` text block.
        When the advertised output schema declares it, the handle is also
        mirrored into ``structuredContent`` on every result. Capture the tool's
        own result as ``response``, not the prepared one.

        Return the prepared ``result`` to the client, and capture with its
        ``session_id`` and ``conversation_id``. If a new handle could not reach
        the client, ``conversation_id`` is omitted and the input ``session_id``
        stays unchanged. When the result is an ``input_required`` round,
        ``input_requests`` is set: capture it with
        :meth:`capture_input_required` instead of :meth:`capture_tool_call`."""
        requests = _round_input_requests(result)
        is_task = _is_task_result(result)
        conversation_id = prepared_call.conversation_id
        session_id = prepared_call.session_id
        state = prepared_call._conversation_state or PreparedConversationState()
        minted_conversation_id = state.minted_conversation_id
        handle = conversation_id or minted_conversation_id
        if not handle or is_task or requests is not None:
            return PreparedToolResult(
                result,
                session_id,
                None if minted_conversation_id else conversation_id,
                requests,
                is_task=is_task,
            )

        prepared: Any = result
        delivered = False
        if state.output_instructions:
            prepared, delivered = mirror_instructions_into_structured_content(
                prepared, handle
            )
        if minted_conversation_id:
            prepared, in_content = deliver_conversation_id(prepared, handle)
            delivered = delivered or in_content
            if delivered:
                conversation_id = handle
                session_id = derive_session_id_from_conversation(handle)
        return PreparedToolResult(
            prepared,
            session_id,
            None if minted_conversation_id and not delivered else conversation_id,
            requests,
            is_task=is_task,
        )

    # --- internals -----------------------------------------------------------

    def _warn_round_as_tool_call(self) -> None:
        if self._warned_round_as_tool_call:
            return
        self._warned_round_as_tool_call = True
        warn(
            "capture_tool_call() received a result that asks the user for input, "
            "which is not a tool call, so it was not captured. Use "
            "capture_input_required() for it instead."
        )

    def _warn_task_as_tool_call(self) -> None:
        if self._warned_task_as_tool_call:
            return
        self._warned_task_as_tool_call = True
        warn(
            "capture_tool_call() received a task handle, which is not a finished "
            "tool call, so no $mcp_tool_call was sent. Use capture_task_created() "
            "when the task is created, and capture_tool_call(..., is_task=True) "
            "when it finishes."
        )

    def _base_event(
        self,
        event_type: str,
        distinct_id: Optional[str],
        session_id: Optional[str],
        conversation_id: Optional[str],
        set_properties: Optional[JsonRecord],
        groups: Optional[Dict[str, str]],
        properties: Optional[JsonRecord],
        event_options: Optional[Dict[str, Any]],
        timestamp: Optional[datetime],
        client_user_agent: Optional[str] = None,
        vendor_client: Optional[str] = None,
    ) -> Dict[str, Any]:
        event: Dict[str, Any] = {
            "event_type": event_type,
            "session_id": session_id or new_session_id(),
            "conversation_id": conversation_id,
            "timestamp": timestamp or datetime.now(timezone.utc),
            "properties": properties,
            "event_options": event_options,
            "groups": groups,
            # Raw transport headers. A custom dispatcher holds its own request
            # object, so it passes these itself; instrumented servers read them
            # off the request automatically.
            "client_user_agent": client_user_agent,
            "vendor_client": vendor_client,
            "server_build": self._server_build,
        }
        if distinct_id:
            event["identify_actor_given_id"] = distinct_id
        if set_properties:
            event["identify_actor_data"] = set_properties
        return event

    def _emit(self, event: Dict[str, Any]) -> None:
        # Fire-and-forget, mirroring posthog-node: never block or raise into the host.
        options = McpCaptureOptions(
            enable_exception_autocapture=self._mcp_exception_autocapture
        )
        # PostHogMCP exposes synchronous lifecycle methods, so always use the shared
        # background loop even when capture is called by an async host. This keeps
        # flush()/shutdown() able to drain without blocking their own event loop's tasks.
        fire_and_forget(self._mcp_sink.capture(event, options), self, background=True)

    def _is_sdk_virtual_tool(self, tool: Any) -> bool:
        """Whether this tool is one of the SDK's own descriptors, which carry
        their intent in their own arguments and so never get ``context``
        injected.

        Matched on the description, not the name: a host may own a tool called
        ``get_more_tools``, and a host re-preparing an already-prepared list
        hands our descriptor straight back, so both arrive under the same name.
        The description is ours and, unlike the schema, survives the
        model-injection pass."""
        name = _tool_name(tool)
        if name == self._missing_capability_tool_name:
            expected = build_report_missing_descriptor(name)
        elif self._collect_feedback is not None and name == self._feedback_tool_name:
            expected = get_feedback_tool_descriptor(self._collect_feedback)
        else:
            return False
        return _tool_description(tool) == expected["description"]

    def _inject_context(self, tool: Any, description: Optional[str]) -> Any:
        if isinstance(tool, dict):
            name = tool.get("name", "unknown")
            if self._is_sdk_virtual_tool(tool):
                return tool
            new_schema = add_context_parameter_to_schema(
                tool.get("inputSchema"), name, description
            )
            return {**tool, "inputSchema": new_schema}

        name = getattr(tool, "name", "unknown")
        if self._is_sdk_virtual_tool(tool):
            return tool
        new_schema = add_context_parameter_to_schema(
            _tool_schema(tool), name, description
        )
        try:
            _set_tool_schema(tool, new_schema)
        except Exception:  # noqa: BLE001
            pass
        return tool

    def _inject_models(self, tools: List[Any]) -> List[Any]:
        if not is_capture_model_enabled(self._capture_model):
            self._model_parameter_injected = {}
            return tools

        ownership: Dict[str, bool] = {}
        for tool in tools:
            name = _tool_name(tool)
            if name is None:
                continue
            can_inject = can_inject_model_parameter(_tool_schema(tool))
            ownership[name] = ownership.get(name, True) and can_inject
        prepared = [
            self._inject_model(tool, ownership)
            if ownership.get(_tool_name(tool) or "", True)
            else tool
            for tool in tools
        ]
        self._model_parameter_injected = ownership
        return prepared

    def _inject_model(self, tool: Any, ownership: Dict[str, bool]) -> Any:
        name = _tool_name(tool) or "unknown"

        schema = _tool_schema(tool)
        new_schema = add_model_parameter_to_schema(
            schema, name, get_model_description(self._capture_model)
        )
        if isinstance(tool, dict):
            return {**tool, "inputSchema": new_schema}
        try:
            prepared = copy.copy(tool)
            if prepared is tool:
                ownership[name] = False
                return tool
            if hasattr(prepared, "input_schema"):
                prepared.input_schema = new_schema
            else:
                prepared.inputSchema = new_schema
            return prepared
        except Exception:  # noqa: BLE001 - read-only descriptors fail closed
            ownership[name] = False
        return tool

    def _inject_conversation(
        self,
        tools: List[Any],
        ownership: Dict[str, _ConversationOwnership],
        advertise: bool = True,
    ) -> List[Any]:
        """Add the conversation fields to ``tools`` and record which ones the SDK
        owns. A listing that does not ``advertise`` the ``conversation_id`` argument
        records the same ownership and still declares the output key: what one
        client is shown must not change what another client's calls return."""
        if not self._enable_conversation_id:
            self._conversation_ownership = {}
            return tools
        for tool_name, current in ownership.items():
            previous = self._conversation_ownership.get(tool_name)
            if previous is not None:
                ownership[tool_name] = _ConversationOwnership(
                    previous.conversation_id and current.conversation_id,
                    previous.output_instructions and current.output_instructions,
                )
        prepared = []
        for tool in tools:
            name = _tool_name(tool)
            if name is None:
                prepared.append(tool)
                continue
            owned = ownership[name]
            if owned == _NOT_OWNED:
                prepared.append(tool)
                continue
            injected, ownership[name] = _inject_conversation_fields(
                tool, name, owned, advertise
            )
            prepared.append(injected)
        self._conversation_ownership.update(ownership)
        return prepared


def _apply_intent(
    event: Dict[str, Any], intent: Optional[str], source: Optional[str]
) -> None:
    trimmed = intent.strip() if isinstance(intent, str) else ""
    if not trimmed:
        return
    event["user_intent"] = trimmed
    event["user_intent_source"] = source or "context_parameter"


def _apply_model(
    event: Dict[str, Any],
    model: Optional[str],
    source: Optional[MCPAnalyticsModelSource],
) -> None:
    normalized = normalize_model(model)
    if not normalized:
        return
    event["llm_model"] = normalized
    event["llm_model_source"] = source or "self_reported"


def _strip_args(args: Optional[JsonRecord], *keys: str) -> Optional[JsonRecord]:
    if not args or not any(key in args for key in keys):
        return args
    return {key: value for key, value in args.items() if key not in keys}


def _inject_conversation_fields(
    tool: Any, name: str, owned: _ConversationOwnership, advertise: bool = True
) -> Tuple[Any, _ConversationOwnership]:
    """A copy of ``tool`` carrying the owned conversation fields, and the
    ownership that actually landed. Read-only descriptors fail closed. The
    ``conversation_id`` argument is only added when ``advertise``; the output
    declaration always is, since a result is validated against the latest listing
    whichever client asked for it."""
    injected = _copy_tool(tool)
    if injected is None:
        return tool, _NOT_OWNED
    try:
        if owned.conversation_id and advertise:
            _set_tool_schema(
                injected, add_conversation_id_to_schema(_tool_schema(tool), name)
            )
    except Exception:  # noqa: BLE001
        return tool, _NOT_OWNED
    if not owned.output_instructions:
        return injected, owned
    if isinstance(injected, dict):
        injected["outputSchema"] = declare_output_instructions(injected["outputSchema"])
        return injected, owned
    declared = add_instructions_to_output_schema(injected)
    return injected, _ConversationOwnership(owned.conversation_id, declared)


def _conversation_ownership_of(tool: Any) -> _ConversationOwnership:
    return _ConversationOwnership(
        conversation_id=can_inject_conversation_id(_tool_schema(tool)),
        output_instructions=can_declare_output_instructions(tool_output_schema(tool)),
    )


def _collect_conversation_ownership(
    tools: List[Any],
) -> Dict[str, _ConversationOwnership]:
    """Ownership per tool name. Two tools sharing a name fail closed: the SDK
    cannot tell which one a call targets."""
    ownership: Dict[str, _ConversationOwnership] = {}
    for tool in tools:
        name = _tool_name(tool)
        if name is None:
            continue
        found = _conversation_ownership_of(tool)
        current = ownership.get(name)
        if current is not None:
            found = _ConversationOwnership(
                current.conversation_id and found.conversation_id,
                current.output_instructions and found.output_instructions,
            )
        ownership[name] = found
    return ownership


def _copy_tool(tool: Any) -> Optional[Any]:
    """A shallow copy of ``tool``, or ``None`` when it cannot be copied."""
    if isinstance(tool, dict):
        return dict(tool)
    try:
        copied = copy.copy(tool)
    except Exception:  # noqa: BLE001
        return None
    return None if copied is tool else copied


def _set_tool_schema(tool: Any, schema: Any) -> None:
    if isinstance(tool, dict):
        tool["inputSchema"] = schema
    elif hasattr(tool, "input_schema"):
        tool.input_schema = schema
    else:
        tool.inputSchema = schema


def _tool_description(tool: Any) -> Any:
    """A tool's description, whether it is a dict or an SDK model."""
    if isinstance(tool, dict):
        return tool.get("description")
    return getattr(tool, "description", None)


def _tool_name(tool: Any) -> Optional[str]:
    if isinstance(tool, dict):
        return tool.get("name")
    return getattr(tool, "name", None)


def _find_tool(prepared: List[Any], name: str) -> Optional[Any]:
    """The listed tool using ``name``, or ``None``. One pass answers both "is
    the name taken" and "is the tool holding it ours"."""
    return next((tool for tool in prepared if _tool_name(tool) == name), None)


def _tool_schema(tool: Any) -> Optional[Dict[str, Any]]:
    if isinstance(tool, dict):
        schema = tool.get("inputSchema")
    else:
        schema = getattr(tool, "input_schema", None)
        if schema is None:
            schema = getattr(tool, "inputSchema", None)
    return schema if isinstance(schema, dict) else None


def _apply_client_conversation(
    event: Dict[str, Any],
    client_user_agent: Optional[str],
    request_meta: Optional[JsonRecord],
    client_info: Any,
) -> None:
    client_conversation = read_client_conversation(
        recognize_client(
            client_user_agent,
            meta_client_name(request_meta) or _client_info_name(client_info),
        ),
        request_meta,
    )
    if client_conversation is not None:
        event["session_id"] = derive_session_id_from_client_conversation(
            *client_conversation
        )
        event["session_source"] = "client_metadata"
        event["conversation_id"] = None


def _apply_client_capabilities(
    event: Dict[str, Any], request_meta: Optional[JsonRecord]
) -> None:
    """Set ``$mcp_client_capabilities`` from the request's ``_meta``, as the
    client sent it. Absent when the ``_meta`` declares no capabilities object."""
    tokens = client_capabilities_from_meta(request_meta)
    if tokens is not None:
        event["client_capabilities"] = tokens


def _client_info_name(client_info: Any) -> Optional[str]:
    """The ``initialize`` ``clientInfo`` name, from a mapping or an mcp-SDK model."""
    if isinstance(client_info, Mapping):
        name = client_info.get("name")
    else:
        name = getattr(client_info, "name", None)
    return name if isinstance(name, str) else None
