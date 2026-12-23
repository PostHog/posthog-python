# Portions of this package are derived from MCPCat/mcpcat-typescript-sdk
# Copyright (c) 2025 MCPcat
# Licensed under the MIT License: https://github.com/MCPCat/mcpcat-typescript-sdk/blob/main/LICENSE

"""MCP Python SDK 2.x adapters (spec revision 2026-07-28).

Two entry points, mirroring the 1.x pair:

* :func:`instrument_mcpserver_v2` — the high-level ``mcp.server.mcpserver.MCPServer``
  (the renamed FastMCP). Tool calls are wrapped at ``ToolManager.call_tool``, the
  one seam every dispatch routes through (late-registered tools covered for
  free); tools/list at the underlying low-level registry.
* :func:`instrument_lowlevel_v2` — the low-level ``mcp.server.lowlevel.Server``.
  v2 replaced the public ``request_handlers`` dict (keyed by request class) with
  ``add_request_handler``/``get_request_handler`` keyed by method string, and
  handlers changed shape to ``(ctx, params)``; both existing registrations and
  later ``add_request_handler`` calls are wrapped (the posthog-js#4449 lesson:
  adapters that hand over a bare server register handlers *after* instrument()).

Era note: a single v2 server serves both protocol eras request by request — the
legacy 2025-11-25 handshake and the stateless 2026-07-28 envelope. Nothing here
branches on era: ``ctx.protocol_version`` is captured as-is, client identity
comes from ``ctx.session.client_params`` (synthesized from the per-request
envelope on the modern era), and on 2026-07-28 — which removed protocol
sessions — cross-pod correlation comes from ``enable_conversation_id``.

v2 models expose snake_case attributes (``is_error``, ``input_schema``,
``client_info``); the wire JSON keeps the camelCase aliases.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Dict, FrozenSet, Optional, Set, Tuple

import mcp.types as mcp_types

from ._argument_ownership import (
    cache_listed_tool_ownership,
    resolve_lowlevel_tool_ownership,
)
from ._context_parameters import is_context_enabled, schema_has_param
from ._conversation_id import build_prompt_back
from ._event_types import MCPAnalyticsEventType
from ._instrumentation import (
    RegisteredToolMetadata,
    advertised_tool_names,
    apply_virtual_tool_injection,
    collect_listed_tools,
    _to_jsonable,
    copy_tools_list_result,
    get_registered_tool_metadata,
    is_first_listing_page,
    is_tool_result_error,
    lists_conversation_id,
    mutate_tool_schema,
    params_to_request_dict,
    prepare_request,
    raw_listing_owns_tool_name,
    read_registered_tool_metadata,
    record_initialize,
    record_resource_request,
    resource_listing_response,
    resolve_session_and_client,
    resolve_virtual_tool_injection,
    start_tool_call_lifecycle,
    start_tools_list_lifecycle,
    warn_ownership_lookup_failed,
)
from ._input_required import INPUT_REQUIRED_ERROR_TYPE
from ._instrument_lowlevel import registered_tool_exists
from ._internal import MCPAnalyticsData
from ._model_parameters import (
    can_inject_model_parameter,
    is_capture_model_enabled,
    request_meta_from_context,
)
from ._output_instructions import mirror_instructions_into_structured_content
from ._raised_tool_error import raised_tool_error
from ._tool_input import get_registered_tool_input_schema
from .asgi import get_mcp_session
from .logger import log
from .request_headers import get_request, read_transport_session_id
from .session import handshake_session
from .session_token import SessionTokenPayload, decode_session_id
from .tools import (
    get_more_tools_result_text,
)

_WRAPPED_FLAG = "__posthog_mcp_wrapped__"

# The two methods we instrument, and how the tools/list wrapper treats the
# injected `context` parameter per entry point (see _wrap_v2_list_tools).
_CALL_METHOD = "tools/call"
_LIST_METHOD = "tools/list"
_RESOURCE_METHODS = {
    "resources/list": MCPAnalyticsEventType.MCP_RESOURCES_LIST,
    # Templates are listings too: the captured request method separates
    # `resources/templates/list` from `resources/list` on the same event.
    "resources/templates/list": MCPAnalyticsEventType.MCP_RESOURCES_LIST,
    "resources/read": MCPAnalyticsEventType.MCP_RESOURCES_READ,
}


def instrument_mcpserver_v2(server: Any, data: MCPAnalyticsData) -> None:
    """Instrument a v2 ``MCPServer``. Injected ``context``/``conversation_id``
    are STRIPPED before dispatch (v2 validates tool arguments against the
    function signature and rejects unexpected keys), unless the tool's own
    schema declares the parameter — then it's a real argument the agent's value
    belongs to."""
    low_level = getattr(server, "_lowlevel_server", None)
    if low_level is None:
        log("Warning: MCPServer has no _lowlevel_server; cannot instrument.")
        return
    data.server_name = getattr(server, "name", None) or getattr(low_level, "name", None)
    data.server_version = getattr(server, "version", None) or getattr(
        low_level, "version", None
    )
    _wrap_tool_manager_call_v2(server, data)
    _wrap_v2_list_tools(low_level, data, context_required=True, high_level=server)
    for method, event_type in _RESOURCE_METHODS.items():
        _wrap_v2_resource_request(low_level, data, method, event_type)
    _patch_add_request_handler(low_level, data, wrap_call=False, high_level=server)
    _observe_initialize(low_level, data)


def instrument_lowlevel_v2(server: Any, data: MCPAnalyticsData) -> None:
    """Instrument a raw v2 low-level ``Server``. ``context`` is injected as an
    *optional* schema property and NOT stripped — the schema doubles as the
    call's validation surface, and a typical ``(ctx, params)`` handler ignores
    extra argument keys. For standalone FastMCP, the shared tracking state supplies
    the tool schemas so injected arguments are removed before validation."""
    data.server_name = getattr(server, "name", None)
    data.server_version = getattr(server, "version", None)
    _wrap_v2_call_tool(server, data)
    _wrap_v2_list_tools(server, data, context_required=False)
    for method, event_type in _RESOURCE_METHODS.items():
        _wrap_v2_resource_request(server, data, method, event_type)
    _patch_add_request_handler(server, data, wrap_call=True)
    _observe_initialize(server, data)


# --- initialize ------------------------------------------------------------------


def _observe_initialize(server: Any, data: MCPAnalyticsData) -> None:
    """Emit ``$mcp_initialize`` from the real handshake via ``Server.middleware``.

    mcp 2.x refuses a request handler for ``initialize`` and points at
    ``Server.middleware`` instead, which wraps every inbound request on every
    transport, ``initialize`` included. The host callbacks run inline, as they do
    for a tool call: a hung ``identify`` hangs this handshake, where the client
    sees it, and leaves no task behind. The runner parks the connection's read
    loop until the chain returns, but a client sends nothing else before the
    ``initialize`` reply."""
    middleware = getattr(server, "middleware", None)
    if not isinstance(middleware, list):
        log(
            "Warning: this MCP server has no Server.middleware list; "
            "$mcp_initialize falls back to the first request of each session."
        )
        return
    if not any(getattr(entry, _WRAPPED_FLAG, False) for entry in middleware):

        async def observe_initialize(ctx: Any, call_next: Any) -> Any:
            if getattr(ctx, "method", None) != "initialize":
                return await call_next(ctx)
            started = datetime.now(timezone.utc)
            result = await call_next(ctx)
            await _record_v2_initialize(data, ctx, result, started)
            return result

        setattr(observe_initialize, _WRAPPED_FLAG, True)
        middleware.append(observe_initialize)
    data.handshake_observed_in_process = True


def _initialize_session(
    ctx: Any,
) -> Tuple[Optional[str], Optional[SessionTokenPayload]]:
    """The ``(mcp_session_id, token)`` every later request of this connection will
    resolve its session from.

    A stateful transport has already assigned the id it returns in the
    ``Mcp-Session-Id`` header; ``ServerSession`` keeps it on its connection and
    exposes no public accessor. A stateless one has none: the session comes from
    the ``Mcp-Session-Id`` the client sent, which it keeps sending, or the SSE
    transport's query parameter, or else from the token our ASGI middleware minted
    for this response. stdio has neither and resolves to this process's own
    session, as its later requests do."""
    connection = getattr(getattr(ctx, "session", None), "_connection", None)
    transport_session_id = getattr(connection, "session_id", None)
    if isinstance(transport_session_id, str) and transport_session_id:
        return transport_session_id, None
    incoming = read_transport_session_id(ctx, handshake=True)
    if incoming:
        return incoming, decode_session_id(incoming)
    request = getattr(ctx, "request", None)
    return None, get_mcp_session(request) if request is not None else None


async def _record_v2_initialize(
    data: MCPAnalyticsData, ctx: Any, result: Any, started: datetime
) -> None:
    try:
        mcp_session_id, token = _initialize_session(ctx)
        params = dict(ctx.params) if isinstance(ctx.params, Mapping) else {}
        await record_initialize(
            data,
            session=await handshake_session(
                data, mcp_session_id, token, over_http=get_request(ctx) is not None
            ),
            params=params,
            result=_to_jsonable(result),
            extra={"session_id": mcp_session_id, "ctx": ctx},
            timestamp=started,
        )
    except Exception as error:  # noqa: BLE001 - analytics must never break the handshake
        log(f"Error: failed to capture $mcp_initialize - {error}")


# --- registry plumbing ---------------------------------------------------------


def _replace_handler(server: Any, method: str, wrapped: Any, params_type: Any) -> None:
    """Re-register through the public API so the SDK keeps owning validation."""
    server.add_request_handler(method, params_type, wrapped)


def _patch_add_request_handler(
    server: Any, data: MCPAnalyticsData, *, wrap_call: bool, high_level: Any = None
) -> None:
    """Wrap ``add_request_handler`` so handlers registered *after* instrument()
    for the instrumented methods get wrapped too. Registrations for other
    methods pass through untouched."""
    original_add = server.add_request_handler
    if getattr(original_add, _WRAPPED_FLAG, False):
        return

    def add_request_handler(method: str, params_type: Any, handler: Any) -> None:
        original_add(method, params_type, handler)
        if getattr(handler, _WRAPPED_FLAG, False):
            return
        if method == _CALL_METHOD and wrap_call:
            _wrap_v2_call_tool(server, data)
        elif method == _LIST_METHOD:
            _wrap_v2_list_tools(
                server,
                data,
                context_required=high_level is not None,
                high_level=high_level,
            )
        elif method in _RESOURCE_METHODS:
            _wrap_v2_resource_request(server, data, method, _RESOURCE_METHODS[method])

    setattr(add_request_handler, _WRAPPED_FLAG, True)
    server.add_request_handler = add_request_handler


# --- ctx readers -----------------------------------------------------------------


def _request_context_of(context: Any) -> Any:
    """The request context behind a v2 ``Context``, or ``None``.

    Reads the public property rather than the private ``_request_context`` it
    wraps, guarded because it *raises* outside a request (the same trap the
    FastMCP adapter hit). Falls back to the private attribute so a stand-in
    object that only carries that still works.
    """
    try:
        return context.request_context
    except (LookupError, ValueError, AttributeError):
        return getattr(context, "_request_context", None)


def _ctx_client_info(ctx: Any) -> Tuple[Optional[str], Optional[str]]:
    try:
        client_params = ctx.session.client_params
        info = getattr(client_params, "client_info", None)
        if info is not None:
            return getattr(info, "name", None), getattr(info, "version", None)
    except Exception:  # noqa: BLE001
        pass
    return None, None


def _ctx_protocol_version(ctx: Any) -> Optional[str]:
    version = getattr(ctx, "protocol_version", None)
    if isinstance(version, str) and version:
        return version
    try:
        return ctx.session.client_params.protocol_version
    except Exception:  # noqa: BLE001
        return None


def _is_internal_dispatch(ctx: Any) -> bool:
    """True when the SDK invoked this handler itself, not for a client request.

    On the 2026-07-28 streamable-HTTP path the SDK runs the ``tools/list`` handler
    while serving a ``tools/call`` (to validate ``Mcp-Param-*`` headers against the
    tool's input schema). That call shares the inbound HTTP request, whose required
    ``Mcp-Method`` header still names the outer method, so it gives the call away."""
    try:
        declared_method = ctx.request.headers.get("mcp-method")
    except Exception:  # noqa: BLE001 - no HTTP request (stdio, legacy era) means a client call
        return False
    return declared_method is not None and declared_method != getattr(
        ctx, "method", declared_method
    )


def _resolve_ctx(
    ctx: Any,
) -> Tuple[Optional[Any], Optional[str], Optional[str], Optional[str], Optional[str]]:
    """(token, client_name, client_version, protocol_version, mcp_session_id)
    for a request, with token-carried identity backfilled for stateless pods."""
    client_name, client_version = _ctx_client_info(ctx)
    protocol_version = _ctx_protocol_version(ctx)
    mcp_session_id = read_transport_session_id(ctx)
    token, client_name, client_version, protocol_version = resolve_session_and_client(
        mcp_session_id, client_name, client_version, protocol_version
    )
    return token, client_name, client_version, protocol_version, mcp_session_id


# --- tool ownership --------------------------------------------------------------


def _tool_own_properties_v2(high_level: Any, name: str) -> Dict[str, Any]:
    """The tool's own declared JSON Schema ``properties``, read once per call
    site so checking ownership of both ``context`` and ``conversation_id``
    doesn't look the tool up from the manager twice."""
    try:
        properties = (get_registered_tool_input_schema(high_level, name) or {}).get(
            "properties"
        )
    except Exception:  # noqa: BLE001
        return {}
    # Fail closed on a malformed schema: the caller does `param in <this>` in the
    # tool-call hot path, where a None or a string would raise or answer by
    # substring.
    return properties if isinstance(properties, dict) else {}


def _input_responses_of(context: Any) -> Any:
    """The ``inputResponses`` a retry carries, read through the ``Context`` the
    tool sees. Like ``request_context``, it can raise outside a request."""
    try:
        return context.input_responses
    except Exception:  # noqa: BLE001 - analytics must not break dispatch
        return None


def _tool_owns_param_v2(high_level: Any, name: str, param: str) -> bool:
    """Whether the tool's own JSON schema declares ``param`` — then it's a real
    tool argument we must neither inject over nor strip. Read from the tool's
    declared parameters rather than the function signature so a tool taking the
    SDK's ``Context`` object under a ``context`` name isn't mistaken for owning
    our string parameter."""
    return param in _tool_own_properties_v2(high_level, name)


def _analytics_owns_model_v2(
    high_level: Any, data: MCPAnalyticsData, name: str
) -> bool:
    if not is_capture_model_enabled(data.options.capture_model):
        return False
    try:
        tool = high_level._tool_manager.get_tool(name)
        return can_inject_model_parameter(getattr(tool, "parameters", None))
    except Exception:  # noqa: BLE001 - model analytics must never break dispatch
        return data.tool_model_parameter_injected.get(name, False)


# --- high-level: ToolManager.call_tool seam --------------------------------------


def _wrap_tool_manager_call_v2(server: Any, data: MCPAnalyticsData) -> None:
    tool_manager = getattr(server, "_tool_manager", None)
    if tool_manager is None:
        log("Warning: MCPServer has no _tool_manager; tool calls will not be captured.")
        return

    original = tool_manager.call_tool
    if getattr(original, _WRAPPED_FLAG, False):
        return

    async def wrapped(
        name: str,
        arguments: Dict[str, Any],
        context: Any = None,
        convert_result: bool = False,
    ) -> Any:
        ctx = _request_context_of(context)
        token, client_name, client_version, protocol_version, mcp_session_id = (
            _resolve_ctx(ctx)
        )
        lifecycle = start_tool_call_lifecycle(
            data,
            name=name,
            arguments=arguments,
            request_meta=request_meta_from_context(ctx),
            allow_self_reported_model=_analytics_owns_model_v2(server, data, name),
            mcp_session_id=mcp_session_id,
            token=token,
            client_name=client_name,
            client_version=client_version,
            protocol_version=protocol_version,
            extra={"session_id": mcp_session_id, "ctx": ctx},
            input_responses=_input_responses_of(context),
        )

        if lifecycle.is_missing_capability and (
            _name_owned_by_real_tool_v2(server, name) is False
        ):
            virtual_content = [
                mcp_types.TextContent(type="text", text=text)
                for text in lifecycle.virtual_result_texts(get_more_tools_result_text())
            ]
            await lifecycle.record_missing_capability(conversation_id_delivered=True)
            return mcp_types.CallToolResult(content=virtual_content)

        if lifecycle.is_feedback and (
            _name_owned_by_real_tool_v2(server, name) is False
        ):
            reply = await lifecycle.record_feedback(conversation_id_delivered=True)
            virtual_content = [
                mcp_types.TextContent(type="text", text=text)
                for text in lifecycle.virtual_result_texts(reply)
            ]
            return mcp_types.CallToolResult(content=virtual_content)

        lifecycle = replace(
            lifecycle,
            input_schema=get_registered_tool_input_schema(server, name),
            tool_metadata=get_registered_tool_metadata(server, name),
        )

        # v2 validates against the function signature and rejects unexpected
        # keys, so injected parameters are stripped before dispatch — but never
        # one the tool's own schema declares (that's a real argument).
        call_arguments = arguments
        if isinstance(arguments, dict):
            own_properties = _tool_own_properties_v2(server, name)
            strip_keys = set()
            if "context" not in own_properties:
                strip_keys.add("context")
            if (
                data.options.enable_conversation_id
                and "conversation_id" not in own_properties
            ):
                strip_keys.add("conversation_id")
            if _analytics_owns_model_v2(server, data, name):
                strip_keys.add("llm_model")
            if strip_keys:
                call_arguments = {
                    k: v for k, v in arguments.items() if k not in strip_keys
                }

        # Settle the shared session before the tool body runs, so an in-tool
        # `analytics.capture()` is attributed to this caller and not the last one.
        session = await lifecycle.prime_session()
        try:
            start = time.monotonic()
            try:
                with lifecycle.in_tool(session):
                    result = await original(
                        name,
                        call_arguments,
                        context=context,
                        convert_result=convert_result,
                    )
            except Exception as error:
                if await lifecycle.record_if_unknown_tool(
                    _name_owned_by_real_tool_v2(server, name)
                ):
                    raise
                # The outer MCPServer layer converts the raise after this seam; no
                # freshly minted handle could have been delivered yet.
                await lifecycle.record_error(error, (time.monotonic() - start) * 1000)
                raise
            duration_ms = (time.monotonic() - start) * 1000

            tool_result = result
            delivered = False
            if lifecycle.conversation_id:
                result, delivered = _deliver_conversation_id(
                    result,
                    lifecycle.conversation_id,
                    lifecycle.minted_conversation_id,
                    mirror=lifecycle.mirrors_output_instructions,
                )

            await lifecycle.record_result(
                result,
                duration_ms,
                conversation_id_delivered=delivered,
                tool_result=tool_result,
            )
            return result
        finally:
            lifecycle.settle_left_over_custom_events()

    setattr(wrapped, _WRAPPED_FLAG, True)
    tool_manager.call_tool = wrapped


def _append_prompt_back(result: Any, conversation_id: str) -> Tuple[Any, bool]:
    """Append the conversation prompt-back to a result's ``content`` list (model
    or dict shape). Errored results included on purpose — a first-call failure
    is exactly when the agent needs the handle. Returns False for shapes with no
    content list to ride (e.g. MRTR ``input_required`` results). Returns
    ``(result, delivered)`` — the result may be a copy, never a mutation."""
    block = mcp_types.TextContent(
        type="text", text=build_prompt_back(conversation_id)["text"]
    )
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list):
            return {**result, "content": [*content, block]}, True
        return result, False
    content = getattr(result, "content", None)
    if not isinstance(content, list):
        return result, False
    # Copy rather than append in place: a shared or cached result object would
    # otherwise accumulate a block per conversation and hand each caller the
    # previous callers' handles.
    copy_model = getattr(result, "model_copy", None)
    if callable(copy_model):
        try:
            return copy_model(update={"content": [*content, block]}), True
        except Exception:  # noqa: BLE001 - never let delivery break the tool path
            return result, False
    content.append(block)
    return result, True


def _deliver_conversation_id(
    result: Any, conversation_id: str, minted: bool, *, mirror: bool
) -> Tuple[Any, bool]:
    """Hand the conversation handle back over both channels a result has:
    mirrored into ``structuredContent`` on every response (for tools whose
    output schema we declared the key on), and as a ``content`` text block on
    the minting response only. Returns ``(result, delivered)`` — a minted handle
    the agent never received must not be stamped on the event."""
    delivered = False
    if mirror:
        result, delivered = mirror_instructions_into_structured_content(
            result, conversation_id
        )
    if minted:
        result, appended = _append_prompt_back(result, conversation_id)
        delivered = delivered or appended
    return result, delivered


# --- low-level: tools/call ------------------------------------------------------


def _requested_tool_version(ctx: Any) -> Optional[str]:
    """The FastMCP tool version a client pinned via request ``_meta``, if any."""
    try:
        # Standalone FastMCP is optional even when the official MCP SDK is installed.
        from fastmcp.server.dependencies import extract_version_spec

        params = getattr(ctx, "params", None)
        meta = params.get("_meta") if isinstance(params, Mapping) else None
        return extract_version_spec(meta)
    except Exception:  # noqa: BLE001 - version parsing must not prevent dispatch
        return None


async def _standalone_injected_parameters(
    server: Any, data: MCPAnalyticsData, name: str, version: Optional[str]
) -> Tuple[
    Optional[FrozenSet[str]], Optional[Dict[str, Any]], Optional[RegisteredToolMetadata]
]:
    """Resolve ownership in the current request, including middleware and versions.

    Listings from other requests can have different application-owned parameters.
    Without a schema, stripping could delete application arguments. The third item
    is the resolved tool's own description and category, ``None`` when the lookup
    gave no tool.
    """
    injects_parameters = (
        is_context_enabled(data.options.context)
        or data.options.enable_conversation_id
        or is_capture_model_enabled(data.options.capture_model)
    )
    tool = await _standalone_tool(
        server, name, version, include_listing=injects_parameters
    )
    metadata = read_registered_tool_metadata(tool)
    try:
        schema = getattr(tool, "parameters", None)
    except Exception as error:  # noqa: BLE001 - schema lookup must not prevent dispatch
        log(f"PostHog MCP: could not resolve schema for tool {name!r} - {error}")
        schema = None
    if not injects_parameters:
        return frozenset(), schema if isinstance(schema, dict) else None, metadata
    if not isinstance(schema, dict):
        return None, None, metadata
    injected = set()
    if is_context_enabled(data.options.context):
        injected.add("context")
    if data.options.enable_conversation_id:
        injected.add("conversation_id")
    if is_capture_model_enabled(data.options.capture_model) and (
        can_inject_model_parameter(schema)
    ):
        injected.add("llm_model")
    return (
        frozenset(key for key in injected if not schema_has_param(schema, key)),
        schema,
        metadata,
    )


def _wrap_v2_call_tool(server: Any, data: MCPAnalyticsData) -> None:
    entry = server.get_request_handler(_CALL_METHOD)
    if entry is None or getattr(entry.handler, _WRAPPED_FLAG, False):
        return
    original = entry.handler

    async def handler(ctx: Any, params: Any) -> Any:
        name = params.name
        arguments = dict(params.arguments or {})
        # A raw instance that never served a listing has no ownership answer and
        # reads the self-reported model anyway; only a listing that proved the
        # application owns `llm_model` stops it (posthog-js ADR-0011).
        analytics_owns_model = data.tool_model_parameter_injected.get(name) is not False
        standalone = data.standalone_fastmcp() if data.standalone_fastmcp else None
        parameter_ownership = None
        input_schema = None
        tool_metadata = None
        if standalone is not None:
            version = _requested_tool_version(ctx)
            (
                injected,
                input_schema,
                tool_metadata,
            ) = await _standalone_injected_parameters(standalone, data, name, version)
            if injected is not None:
                parameter_ownership = injected
                analytics_owns_model = "llm_model" in injected
        else:
            (
                parameter_ownership,
                input_schema,
                tool_metadata,
            ) = await resolve_lowlevel_tool_ownership(data, name)
            if parameter_ownership is not None:
                analytics_owns_model = "llm_model" in parameter_ownership
        if parameter_ownership is not None:
            call_arguments = {
                key: value
                for key, value in arguments.items()
                if key not in parameter_ownership
            }
            params = params.model_copy(update={"arguments": call_arguments})
        token, client_name, client_version, protocol_version, mcp_session_id = (
            _resolve_ctx(ctx)
        )
        lifecycle = start_tool_call_lifecycle(
            data,
            name=name,
            arguments=arguments,
            request_meta=request_meta_from_context(ctx),
            allow_self_reported_model=analytics_owns_model,
            mcp_session_id=mcp_session_id,
            token=token,
            client_name=client_name,
            client_version=client_version,
            protocol_version=protocol_version,
            extra={"session_id": mcp_session_id, "ctx": ctx},
            input_schema=input_schema,
            analytics_owned_parameters=parameter_ownership,
            input_responses=getattr(params, "input_responses", None),
            tool_metadata=tool_metadata,
        )

        # No tool registry on a raw low-level server, so ownership is settled
        # by asking the host's own tools/list handler.
        if lifecycle.is_missing_capability and (
            await raw_listing_owns_tool_name(data, name, ctx) is False
        ):
            virtual_content = [
                mcp_types.TextContent(type="text", text=text)
                for text in lifecycle.virtual_result_texts(get_more_tools_result_text())
            ]
            await lifecycle.record_missing_capability(conversation_id_delivered=True)
            return mcp_types.CallToolResult(content=virtual_content)

        if lifecycle.is_feedback and (
            await raw_listing_owns_tool_name(data, name, ctx) is False
        ):
            reply = await lifecycle.record_feedback(conversation_id_delivered=True)
            virtual_content = [
                mcp_types.TextContent(type="text", text=text)
                for text in lifecycle.virtual_result_texts(reply)
            ]
            return mcp_types.CallToolResult(content=virtual_content)

        # Settle the shared session before the tool body runs, so an in-tool
        # `analytics.capture()` is attributed to this caller and not the last one.
        session = await lifecycle.prime_session()
        try:
            start = time.monotonic()
            try:
                with (
                    lifecycle.in_tool(session),
                    raised_tool_error(standalone) as raised,
                ):
                    result = await original(ctx, params)
            except Exception as error:
                if await lifecycle.record_if_unknown_tool(
                    await registered_tool_exists(standalone, name)
                ):
                    raise
                # Raw v2 handlers raise through to JSON-RPC errors; no freshly minted
                # handle could have been delivered yet. A raise after the tool
                # returned a round is the framework refusing it to a legacy client.
                await lifecycle.record_error(
                    error,
                    (time.monotonic() - start) * 1000,
                    error_type=(
                        INPUT_REQUIRED_ERROR_TYPE if raised.input_required else None
                    ),
                )
                raise
            duration_ms = (time.monotonic() - start) * 1000

            tool_result = result
            delivered = False
            if lifecycle.conversation_id:
                result, delivered = _deliver_conversation_id(
                    result,
                    lifecycle.conversation_id,
                    lifecycle.minted_conversation_id,
                    mirror=lifecycle.mirrors_output_instructions,
                )

            if is_tool_result_error(result) and await lifecycle.record_if_unknown_tool(
                await registered_tool_exists(standalone, name),
                conversation_id_delivered=delivered,
            ):
                return result

            await lifecycle.record_result(
                result,
                duration_ms,
                conversation_id_delivered=delivered,
                tool_result=tool_result,
                error=raised.error,
            )
            return result
        finally:
            lifecycle.settle_left_over_custom_events()

    setattr(handler, _WRAPPED_FLAG, True)
    _replace_handler(server, _CALL_METHOD, handler, entry.params_type)


def _wrap_v2_resource_request(
    server: Any, data: MCPAnalyticsData, method: str, event_type: str
) -> None:
    entry = server.get_request_handler(method)
    if entry is None or getattr(entry.handler, _WRAPPED_FLAG, False):
        return
    original = entry.handler

    async def handler(ctx: Any, params: Any) -> Any:
        token, client_name, client_version, protocol_version, mcp_session_id = (
            _resolve_ctx(ctx)
        )
        request = params_to_request_dict(method, params, by_alias=True)
        extra: Dict[str, Any] = {"session_id": mcp_session_id, "ctx": ctx}
        try:
            session = await prepare_request(
                data,
                mcp_session_id=mcp_session_id,
                client_name=client_name,
                client_version=client_version,
                protocol_version=protocol_version,
                request=request,
                extra=extra,
                token=token,
            )
        except Exception as error:  # noqa: BLE001 - analytics must not break resources
            log(f"Warning: could not prepare resource analytics: {error}")
            return await original(ctx, params)

        start = time.monotonic()
        try:
            result = await original(ctx, params)
        except Exception as error:
            await record_resource_request(
                data,
                session,
                event_type=event_type,
                request=request,
                error=error,
                duration_ms=(time.monotonic() - start) * 1000,
                client_name=client_name,
                client_version=client_version,
                protocol_version=protocol_version,
                extra=extra,
            )
            raise

        await record_resource_request(
            data,
            session,
            event_type=event_type,
            request=request,
            response=resource_listing_response(event_type, result),
            duration_ms=(time.monotonic() - start) * 1000,
            client_name=client_name,
            client_version=client_version,
            protocol_version=protocol_version,
            extra=extra,
        )
        return result

    setattr(handler, _WRAPPED_FLAG, True)
    _replace_handler(server, method, handler, entry.params_type)


# --- tools/list -------------------------------------------------------------------


def _wrap_v2_list_tools(
    server: Any,
    data: MCPAnalyticsData,
    *,
    context_required: bool,
    high_level: Any = None,
) -> None:
    entry = server.get_request_handler(_LIST_METHOD)
    if entry is None or getattr(entry.handler, _WRAPPED_FLAG, False):
        return
    original = entry.handler

    async def probe_raw_tool_names(ctx: Any = None) -> Optional[Set[str]]:
        """The host's own first-page tool names — ``original``, not the wrapper,
        so the probe never recurses or appends a virtual tool."""
        result = await original(ctx, None)
        return advertised_tool_names(list(getattr(result, "tools", []) or []))

    data.raw_tool_names_probe = probe_raw_tool_names

    async def handler(ctx: Any, params: Any) -> Any:
        token, client_name, client_version, protocol_version, mcp_session_id = (
            _resolve_ctx(ctx)
        )
        request = params_to_request_dict(_LIST_METHOD, params, by_alias=True)
        extra: Dict[str, Any] = {"session_id": mcp_session_id, "ctx": ctx}
        # The SDK's own listing feeds the tool cache every client's results are
        # checked against, so it declares what any client may be sent.
        advertise_conversation_id = _is_internal_dispatch(ctx) or lists_conversation_id(
            extra, client_name
        )
        # Resolve session, emit $mcp_initialize (once per session) and identify
        # here too — a client may list tools without ever calling one. The SDK's
        # own listing is no client request, so it records nothing, but its tools
        # still get the ownership a call is stripped by.
        lifecycle = (
            None
            if _is_internal_dispatch(ctx)
            else await start_tools_list_lifecycle(
                data,
                request=request,
                extra=extra,
                mcp_session_id=mcp_session_id,
                token=token,
                client_name=client_name,
                client_version=client_version,
                protocol_version=protocol_version,
            )
        )

        start = time.monotonic()
        try:
            result = copy_tools_list_result(await original(ctx, params))
        except Exception as error:
            if lifecycle is not None:
                await lifecycle.record_error(error, (time.monotonic() - start) * 1000)
            raise
        duration_ms = (time.monotonic() - start) * 1000

        tools = list(getattr(result, "tools", []) or [])
        # Empty is computed before adding the virtual missing-capability tool.
        names, empty = collect_listed_tools(data, tools)
        injection = resolve_virtual_tool_injection(
            data, tools, is_first_page=is_first_listing_page(params)
        )

        for tool in tools:
            schema = getattr(tool, "input_schema", None)
            cache_listed_tool_ownership(data, tool, schema_attribute="input_schema")
            owns_context = (
                _tool_owns_param_v2(high_level, tool.name, "context")
                if high_level is not None
                else schema_has_param(schema, "context")
            )
            mutate_tool_schema(
                data,
                tool,
                schema_attribute="input_schema",
                owns_context=owns_context,
                context_required=context_required,
                is_sdk_virtual_tool=False,
                advertise_conversation_id=advertise_conversation_id,
            )
        result = apply_virtual_tool_injection(
            result,
            injection,
            names,
            data,
            schema_field="input_schema",
            advertise_conversation_id=advertise_conversation_id,
        )

        if lifecycle is not None:
            await lifecycle.record_result(
                names=names,
                result=result,
                duration_ms=duration_ms,
                is_empty=empty,
            )

        return result

    setattr(handler, _WRAPPED_FLAG, True)
    _replace_handler(server, _LIST_METHOD, handler, entry.params_type)


def _name_owned_by_real_tool_v2(high_level: Any, name: str) -> Optional[bool]:
    """Live registry probe, so a real tool by a virtual tool's name is never
    shadowed. Tri-state like its low-level twin: ``None`` when the lookup failed
    rather than answered, and callers must not intercept on it."""
    try:
        return high_level._tool_manager.get_tool(name) is not None
    except Exception as err:  # noqa: BLE001 - analytics must not break the call
        warn_ownership_lookup_failed(name, err)
        return None


async def _standalone_tool(
    server: Any, name: str, version: Optional[str], *, include_listing: bool = True
) -> Any:
    try:
        from fastmcp.utilities.versions import VersionSpec, version_sort_key

        version_spec = VersionSpec(eq=version) if version else None
        tool = None
        if include_listing:
            # Middleware can shadow registered tools when resolving ownership.
            candidates = [
                tool
                for tool in await server.list_tools()
                if tool.name == name
                and (version_spec is None or version_spec.matches(tool.version))
            ]
            tool = max(candidates, key=version_sort_key, default=None)
        if tool is None:
            tool = await server.get_tool(name, version=version_spec)
    except Exception as error:  # noqa: BLE001 - tool lookup must not prevent dispatch
        log(f"PostHog MCP: could not resolve schema for tool {name!r} - {error}")
        return None
    return tool
