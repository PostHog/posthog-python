# Portions of this package are derived from MCPCat/mcpcat-typescript-sdk
# Copyright (c) 2025 MCPcat
# Licensed under the MIT License: https://github.com/MCPCat/mcpcat-typescript-sdk/blob/main/LICENSE

"""Shared MCP request lifecycles used by both the FastMCP and low-level server
adapters. The adapters resolve transport-specific details (client info, session
id, raw result shape) and delegate analytics policy here so both stay in sync."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import concurrent.futures
import copy
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import (
    Any,
    Iterator,
    Dict,
    FrozenSet,
    List,
    Literal,
    NamedTuple,
    Optional,
    Set,
)

from ._capture import capture_event
from ._context_parameters import (
    add_context_parameter_to_schema,
    get_context_description,
    is_context_enabled,
    schema_has_param,
)
from ._conversation_id import (
    add_conversation_id_to_schema,
    content_with_handle,
    resolve_conversation_id,
)
from ._event_types import MCPAnalyticsEventType
from ._exceptions import capture_exception, http_status
from .feedback import (
    build_feedback_event_properties,
    build_feedback_intent,
    get_feedback_tool_descriptor,
    handle_feedback,
    parse_feedback_report,
    resolve_collect_feedback_options,
    resolve_send_feedback_tool_name,
)
from ._input_required import (
    INPUT_REQUIRED_ERROR_TYPE,
    LEGACY_INPUT_REQUIRED_MESSAGE,
    input_requests,
    input_responses as normalize_input_responses,
    is_legacy_revision,
    methods_of,
)
from ._tasks import is_task_result
from ._intent import resolve_tool_call_intent, set_event_intent
from ._internal import (
    MCPAnalyticsData,
    handle_identify,
    resolve_event_options,
    resolve_event_properties,
)
from ._tool_input import get_tool_input_properties
from ._model_parameters import (
    add_model_parameter_to_schema,
    get_model_description,
    is_capture_model_enabled,
    resolve_model,
)
from ._output_instructions import add_instructions_to_output_schema
from .constants import is_sessionless_protocol_version
from .logger import log, warn
from .request_headers import get_request
from ._sanitization import build_captured_mcp_parameters
from ._client_capabilities import stamp_client_capabilities
from ._transport_identity import stamp_transport_identity
from ._client_conversation import (
    ClientConversation,
    ClientConversationRow,
    meta_client_name,
    read_client_conversation,
    recognize_client,
    request_user_agent,
)
from .session import (
    ResolvedSession,
    PendingCustomEvents,
    bind_in_tool_session,
    resolve_anchored_session,
    resolve_session_id_with_source,
    touch_connection_session,
)
from .session_token import SessionTokenPayload, decode_session_id
from .tools import resolve_missing_capability_tool_name
from .types import CollectFeedbackOptions, FeedbackReport, ToolInputOptions

# The virtual tools this SDK advertises into tools/list. Every piece of per-tool
# policy -- enable switch, configured name, warning text, warn-once
# bookkeeping, warning text -- is keyed by kind so the two can't drift apart.
VIRTUAL_TOOL_MISSING_CAPABILITY = "missing_capability"
VIRTUAL_TOOL_FEEDBACK = "feedback"

# Why a collision happened, which picks the warning's wording. Named so a typo
# is a type error instead of silently getting the "blocked" text.
VirtualToolCollisionVariant = Literal["blocked", "duplicate", "shadowed"]

# The option that renames each virtual tool, quoted verbatim in the collision
# warnings.
_VIRTUAL_TOOL_RENAME_OPTION = {
    VIRTUAL_TOOL_MISSING_CAPABILITY: 'MCPAnalyticsOptions(missing_capability_tool_name="...")',
    VIRTUAL_TOOL_FEEDBACK: 'MCPAnalyticsOptions(collect_feedback=CollectFeedbackOptions(tool_name="..."))',
}
_VIRTUAL_TOOL_EVENT = {
    VIRTUAL_TOOL_MISSING_CAPABILITY: "$mcp_missing_capability",
    VIRTUAL_TOOL_FEEDBACK: "$mcp_feedback",
}

# Keep strong refs to in-flight capture tasks/futures and their lifecycle owners so
# they aren't GC'd mid-flight and lifecycle drains can select only their own work.
_BACKGROUND_TASKS: Dict[Any, Any] = {}
_tasks_lock = threading.Lock()

# A single daemon event loop for hosts with no running loop (sync dispatchers
# like PostHogMCP). Created lazily and reused, so we never leak a loop per call.
_bg_loop: Optional[asyncio.AbstractEventLoop] = None
_bg_loop_lock = threading.Lock()


def _reinit_background_loop_after_fork() -> None:
    """Drop background-loop state inherited by a forked child.

    The loop's daemon thread does not survive ``fork()``, and its lock may have
    been held by a vanished thread. Replace the state without acquiring the old
    lock or trying to close the inherited loop, which can no longer be driven.
    """
    global _BACKGROUND_TASKS, _tasks_lock, _bg_loop, _bg_loop_lock
    _BACKGROUND_TASKS = {}
    _tasks_lock = threading.Lock()
    _bg_loop = None
    _bg_loop_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reinit_background_loop_after_fork)


def _get_background_loop() -> asyncio.AbstractEventLoop:
    global _bg_loop
    if _bg_loop is None:
        with _bg_loop_lock:
            if _bg_loop is None:
                loop = asyncio.new_event_loop()
                threading.Thread(
                    target=loop.run_forever, name="posthog-mcp-capture", daemon=True
                ).start()
                _bg_loop = loop
    return _bg_loop


def _track_task(task: Any, owner: Any) -> None:
    with _tasks_lock:
        _BACKGROUND_TASKS[task] = owner
    task.add_done_callback(_on_task_done)


def _on_task_done(task: Any) -> None:
    with _tasks_lock:
        _BACKGROUND_TASKS.pop(task, None)
    try:
        if not task.cancelled() and task.exception() is not None:
            log(f"background capture task failed: {task.exception()}")
    except Exception:  # noqa: BLE001 - never let bookkeeping raise
        pass


def fire_and_forget(
    coro: Optional[Any], owner: Any, *, background: bool = False
) -> None:
    """Schedule capture work and associate it with its lifecycle owner.

    Async instrumentation uses its current loop. Sync-only owners can request the
    shared background loop so their synchronous lifecycle methods can safely drain
    captures even when invoked by a host that also has a running event loop.
    """
    if coro is None:
        return
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None

    if background or running_loop is None:
        loop = _get_background_loop()
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        _track_task(future, owner)
        return

    task = running_loop.create_task(coro)
    _track_task(task, owner)


async def drain_pending(owner: Any) -> None:
    """Await this owner's in-flight captures bound to the current event loop."""
    loop = asyncio.get_running_loop()
    with _tasks_lock:
        tasks = [
            task
            for task, task_owner in _BACKGROUND_TASKS.items()
            if task_owner is owner
            and isinstance(task, asyncio.Task)
            and task.get_loop() is loop
            and not task.done()
        ]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def drain_pending_sync(owner: Any, timeout: Optional[float] = None) -> None:
    """Block until this owner's shared-background-loop captures finish."""
    with _tasks_lock:
        futures = [
            task
            for task, task_owner in _BACKGROUND_TASKS.items()
            if task_owner is owner
            and isinstance(task, concurrent.futures.Future)
            and not task.done()
        ]
    if futures:
        concurrent.futures.wait(futures, timeout=timeout)


def is_tool_result_error(result: Any) -> bool:
    """MCP tool results signal errors via ``isError: true`` rather than raising.
    The attribute is ``isError`` on MCP SDK 1.x models and ``is_error`` on 2.x
    (wire JSON unchanged); check both shapes."""
    if isinstance(result, dict):
        return result.get("isError") is True or result.get("is_error") is True
    is_error = getattr(result, "is_error", None)
    if is_error is not None:
        return is_error is True
    return getattr(result, "isError", None) is True


def build_tool_call_request(
    name: str, arguments: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    return {
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
    }


def _captured_parameters(
    data: MCPAnalyticsData, request: Any, **strip: Any
) -> Optional[Dict[str, Any]]:
    if not data.options.capture_parameters:
        return None
    return build_captured_mcp_parameters(request, **strip)


def _set_error(event: Dict[str, Any], error: Any, capture_error_messages: bool) -> None:
    withhold = not capture_error_messages
    # Only an exception has a type and a stack worth keeping without its text.
    event["error"] = capture_exception(
        "" if withhold and not isinstance(error, BaseException) else error
    )
    event["withhold_error_text"] = withhold


def _to_jsonable(obj: Any) -> Any:
    if hasattr(obj, "model_dump"):
        # by_alias so captured payloads keep the camelCase wire shape on both MCP
        # SDK majors (2.x renamed model attributes to snake_case but kept the
        # aliases); 1.x field names are already the wire names, so this is a no-op.
        try:
            return obj.model_dump(mode="json", by_alias=True)
        except Exception:  # noqa: BLE001
            return str(obj)
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(item) for item in obj]
    if isinstance(obj, dict):
        return {key: _to_jsonable(value) for key, value in obj.items()}
    return obj


def _wrap_response(result: Any) -> Any:
    """Shape a tool result into the ``{content: [...]}`` form the sanitizer
    understands (so image/audio/blob blocks get redacted)."""
    serialized = _to_jsonable(result)
    if isinstance(serialized, list):
        return {"content": serialized}
    return serialized


async def record_initialize(
    data: MCPAnalyticsData,
    *,
    session: ResolvedSession,
    params: Dict[str, Any],
    result: Any,
    extra: Optional[Dict[str, Any]],
    timestamp: datetime,
) -> None:
    """Emit ``$mcp_initialize`` for an ``initialize`` the client sent.

    The Python MCP SDK answers ``initialize`` itself (mcp 1.x inside
    ``ServerSession``; mcp 2.x refuses a handler for it), so the seams that observe
    it — ``Server.middleware`` on 2.x, the ASGI middleware on 1.x over HTTP — call
    this inline in the handshake request once it has succeeded. ``result`` is the
    server's reply where the seam can read it, else ``None``. Identify runs first
    so the event is attributed on the pod that served the handshake, which on a
    stateless fleet may never see this client again. The capture itself runs after,
    in the background, as for every other event."""

    request = {"method": "initialize", "params": params}
    await handle_identify(data, session.session_id, request, extra)
    # The option stops only the event. Identify still runs, so later events of
    # the session keep an identity that only the handshake can resolve.
    if not data.options.send_initialize_event:
        return

    def text(value: Any) -> Optional[str]:
        return value if isinstance(value, str) and value else None

    client_info = params.get("clientInfo")
    client_info = client_info if isinstance(client_info, dict) else {}
    agreed = result.get("protocolVersion") if isinstance(result, dict) else None
    data.mark_session_initialized(session.session_id)
    event: Dict[str, Any] = {
        "event_type": MCPAnalyticsEventType.MCP_INITIALIZE,
        "session_id": session.session_id,
        "session_source": session.source,
        "client_name": text(client_info.get("name")),
        "client_version": text(client_info.get("version")),
        "protocol_version": text(agreed) or text(params.get("protocolVersion")),
        "parameters": request if data.options.capture_parameters else None,
        "response": result,
        "timestamp": timestamp,
    }
    await _apply_event_properties(data, event, request, extra)
    await _apply_event_options(data, event, request, extra)
    stamp_transport_identity(event, extra)
    # The handshake's own `_meta`, never its `params.capabilities`. The mcp 1.x
    # ASGI seam has no request context, so its handshake carries none.
    stamp_client_capabilities(event, extra)
    fire_and_forget(capture_event(data, event), data)


# ASGI scope key a bound ``PostHogMcpStatelessSessionMiddleware`` sets to the
# tracking state whose handshakes it captures, on each request it passes on.
HANDSHAKE_OBSERVER_KEY = "posthog_mcp_handshake_observer"


def _first_request_stands_in_for_initialize(
    data: MCPAnalyticsData, session_source: str, extra: Optional[Dict[str, Any]]
) -> bool:
    """Whether this request has to stand in for an ``initialize`` nothing observed.

    Only where no seam sees the real handshake: mcp 1.x over stdio (one client per
    process, so its first request is as good as the handshake), and an mcp 1.x HTTP
    request that did not pass a middleware bound to this server. Never for a
    conversation-anchored session: it belongs to a chat, not to a handshake, and
    synthesizing one there is how a single connection used to report two. So a
    client whose first request already echoes a conversation reports no initialize
    here. The same goes for a session anchored by the client's own conversation id,
    and for one that lives for a single sessionless request."""
    if data.handshake_observed_in_process:
        return False
    if session_source in ("conversation", "client_metadata", "request"):
        return False
    scope = getattr(get_request(extra), "scope", None)
    return not (isinstance(scope, dict) and scope.get(HANDSHAKE_OBSERVER_KEY) is data)


async def _maybe_emit_initialize(
    data: MCPAnalyticsData,
    session: ResolvedSession,
    client_name: Optional[str],
    client_version: Optional[str],
    extra: Optional[Dict[str, Any]],
    protocol_version: Optional[str] = None,
) -> None:
    """Emit ``$mcp_initialize`` once per session from its first request, where no
    seam observes the real ``initialize`` (see
    :func:`_first_request_stands_in_for_initialize`)."""
    if not data.options.send_initialize_event:
        return
    if not _first_request_stands_in_for_initialize(data, session.source, extra):
        return
    if session.session_id in data.initialized_sessions:
        return
    data.mark_session_initialized(session.session_id)
    event: Dict[str, Any] = {
        "event_type": MCPAnalyticsEventType.MCP_INITIALIZE,
        "session_id": session.session_id,
        "session_source": session.source,
        "client_name": client_name,
        "client_version": client_version,
        "protocol_version": protocol_version,
        "timestamp": datetime.now(timezone.utc),
    }
    request = {"method": "initialize", "params": {}}
    await _apply_event_properties(data, event, request, extra)
    await _apply_event_options(data, event, request, extra)
    stamp_transport_identity(event, extra)
    stamp_client_capabilities(event, extra)
    fire_and_forget(capture_event(data, event), data)


async def _apply_event_properties(
    data: MCPAnalyticsData,
    event: Dict[str, Any],
    request: Dict[str, Any],
    extra: Optional[Dict[str, Any]],
) -> None:
    """Resolve the customer's ``event_properties`` callback and stamp it onto the
    event — applied to every auto-captured event type, matching the TS SDK."""
    props = await resolve_event_properties(data, request, extra)
    if props is not None:
        event["properties"] = props


async def _apply_event_options(
    data: MCPAnalyticsData,
    event: Dict[str, Any],
    request: Dict[str, Any],
    extra: Optional[Dict[str, Any]],
) -> None:
    """Resolve the customer's ``event_options`` callback onto the event, for the
    same events as ``event_properties``."""
    options = await resolve_event_options(data, request, extra)
    if options is not None:
        event["callback_event_options"] = options


def resolve_session_and_client(
    raw_session_id: Optional[str],
    client_name: Optional[str],
    client_version: Optional[str],
    protocol_version: Optional[str] = None,
) -> tuple[Optional[SessionTokenPayload], Optional[str], Optional[str], Optional[str]]:
    """Decode a replayed ``Mcp-Session-Id`` value as a self-encoded session token,
    and backfill the client name/version/protocol version from it when the live
    transport supplied none (the stateless-pod case, where ``initialize`` was never
    seen here).

    Returns ``(token, client_name, client_version, protocol_version)``; ``token`` is
    ``None`` when the header isn't one of our tokens (a plain UUID, JWT, or nothing)."""
    token = decode_session_id(raw_session_id)
    if token is not None:
        client_name = client_name or token.client_name
        client_version = client_version or token.client_version
        protocol_version = protocol_version or token.protocol_version
    return token, client_name, client_version, protocol_version


def _warn_stateless_session_not_wired(data: MCPAnalyticsData) -> None:
    """Warn once per server when a tool call/listing arrives over HTTP but the
    session still had to come from this process's memory.

    That is the fingerprint of a stateless/multi-pod server whose mint middleware
    never attached — most often because the ASGI app was built (or mounted from
    another module) *before* ``instrument()`` ran, so wrapping the app factories
    couldn't retrofit the already-built app. The result is a silently fragmented
    ``$session_id``; this makes that failure loud instead of dark-in-prod."""
    if data.warned_no_stateless_session:
        return
    data.warned_no_stateless_session = True
    warn(
        "Warning: an MCP tool request arrived over streamable HTTP with no session id, so "
        "PostHog generated a $session_id for that request alone, so the client's "
        "requests fragment into one session each. This usually means "
        "PostHogMcpStatelessSessionMiddleware never attached "
        "— e.g. the ASGI app was built or mounted before instrument() ran. If you build "
        "the app yourself, add the middleware explicitly: "
        "app.add_middleware(PostHogMcpStatelessSessionMiddleware). "
        "Enabling conversation ids (MCPAnalyticsOptions(enable_conversation_id=True)) also "
        "anchors the session without any middleware. "
        "See posthog/mcp/README.md (stateless / multi-pod servers)."
    )


async def prepare_request(
    data: MCPAnalyticsData,
    *,
    mcp_session_id: Optional[str],
    client_name: Optional[str],
    client_version: Optional[str],
    request: Dict[str, Any],
    extra: Optional[Dict[str, Any]],
    token: Optional[SessionTokenPayload] = None,
    protocol_version: Optional[str] = None,
    conversation_id: Optional[str] = None,
    client_conversation: Optional[ClientConversation] = None,
) -> ResolvedSession:
    """Resolve the session, run identify, then emit initialize if this request
    has to stand in for an unobserved handshake. Returns the session to stamp on
    the event for this request: its id, and the source that grouped it.

    ``conversation_id`` is the agent's handle for this request, and when present
    it anchors the session (ADR-0004) so every event of the request — initialize
    and the call itself — lands in the conversation's session rather than this
    instance's.

    Callers pass it only for a handle the agent **echoed**. A freshly minted one
    is unproven: this runs before the call, so delivery cannot be known yet, and
    if the prompt-back turns out to be undeliverable (an exception converted
    outside our seam, a result with nothing to carry it) the events would strand
    in a session nobody holds while the next call mints another — one orphan
    session per call, worse than not anchoring at all. An echo is the only proof
    of delivery, so the minting call stays in the transport/memory session and
    everything after it anchors.

    ``token`` is the decoded self-encoded session token (see ``session_token.py``);
    when present it takes precedence over ``mcp_session_id`` and carries the client
    identity across stateless pods.

    Identify runs *before* initialize so the resolved identity is already in the cache
    when ``capture_event`` builds the initialize event — otherwise the first
    ``$mcp_initialize`` is anonymous even when identify resolves on the same request.
    Where a seam observes the real handshake (:func:`record_initialize`), nothing
    is synthesized here.

    A request that reached us over HTTP with no session has nothing correlating it
    with the client's other requests, which on a stateless server means the mint
    middleware never attached — warn once rather than fragment silently."""
    session = await resolve_session_id_with_source(
        data,
        mcp_session_id,
        token=token,
        conversation_id=conversation_id,
        client_conversation=client_conversation,
        over_http=get_request(extra) is not None,
    )
    await _open_request(
        data, session, client_name, client_version, request, extra, protocol_version
    )
    return session


async def _open_request(
    data: MCPAnalyticsData,
    session: ResolvedSession,
    client_name: Optional[str],
    client_version: Optional[str],
    request: Dict[str, Any],
    extra: Optional[Dict[str, Any]],
    protocol_version: Optional[str],
) -> None:
    if session.source == "request" and not is_sessionless_protocol_version(
        protocol_version
    ):
        _warn_stateless_session_not_wired(data)
    await handle_identify(data, session.session_id, request, extra)
    await _maybe_emit_initialize(
        data, session, client_name, client_version, extra, protocol_version
    )


@dataclass
class ToolCallLifecycle:
    """Common analytics policy for one tool call.

    Adapters still own request-context lookup, argument stripping, dispatch, result
    shape, and conversation-id delivery. This object only keeps the shared session,
    missing-capability, and capture ordering in one place.
    """

    data: MCPAnalyticsData
    name: str
    arguments: Optional[Dict[str, Any]]
    request_meta: Optional[Dict[str, Any]]
    client: Optional[ClientConversationRow]
    client_conversation: Optional[ClientConversation]
    allow_self_reported_model: bool
    analytics_owned_parameters: Optional[FrozenSet[str]]
    request: Dict[str, Any]
    extra: Dict[str, Any]
    mcp_session_id: Optional[str]
    token: Optional[SessionTokenPayload]
    client_name: Optional[str]
    client_version: Optional[str]
    protocol_version: Optional[str]
    # ``None`` when the virtual tool is disabled, so every downstream decision
    # treats a real tool by that name like any other tool's.
    missing_name: Optional[str]
    feedback_options: Optional[CollectFeedbackOptions]
    feedback_name: Optional[str]
    conversation_id: Optional[str]
    minted_conversation_id: bool
    input_schema: Any
    # Read when the call starts: the SDK validates the result against the schema it
    # held then, so a listing that lands while the tool awaits must not change it.
    mirrors_output_instructions: bool
    pending_custom_events: PendingCustomEvents = field(
        default_factory=PendingCustomEvents
    )
    arrival: Optional[ResolvedSession] = None
    # The answers a retry carries to the previous `input_required` round.
    input_responses: Optional[Dict[str, Any]] = None
    # ``None`` when no registry could answer, so the event falls back to what a
    # listing cached.
    tool_metadata: Optional["RegisteredToolMetadata"] = None

    @property
    def is_missing_capability(self) -> bool:
        return self.missing_name is not None and self.name == self.missing_name

    @property
    def is_feedback(self) -> bool:
        return self.feedback_name is not None and self.name == self.feedback_name

    async def prepare_session(self, conversation_id: Optional[str]) -> ResolvedSession:
        arrival = await self.prime_session()
        if arrival.source == "generated":
            await touch_connection_session(self.data)
        session = (
            resolve_anchored_session(conversation_id, self.client_conversation)
            or arrival
        )
        await _open_request(
            self.data,
            session,
            self.client_name,
            self.client_version,
            self.request,
            self.extra,
            self.protocol_version,
        )
        return session

    async def prime_session(self) -> ResolvedSession:
        """Point the shared per-server session at *this* request before the tool body runs.

        ``McpAnalytics.capture()`` reads ``data.session_id`` for custom in-tool
        events. The conversation anchor can only be resolved after the call (we
        don't know until then whether the agent received the handle), so without
        this the tool body would read whatever the *previous* request left behind
        and attribute a custom event to the wrong caller. Emits nothing — it only
        settles the transport/memory session an in-tool event should belong to.

        A client conversation id never reaches this shared state: it names one chat,
        and a concurrent request would read it. A call that carries one is primed
        like any other, which also counts its arrival on a one-client connection.
        """
        if self.arrival is None:
            self.arrival = await resolve_session_id_with_source(
                self.data,
                self.mcp_session_id,
                token=self.token,
                over_http=get_request(self.extra) is not None,
                tool_call=True,
            )
        return self.arrival

    @contextmanager
    def in_tool(self, primed: ResolvedSession) -> Iterator[None]:
        """Scope the tool body to this call: its custom events wait in
        :attr:`pending_custom_events` until the call settles, like the call's own
        event."""
        pending = self.pending_custom_events
        # What a call that records nothing settles with: its client id or echoed
        # handle, else the primed session (a minted handle counts only once delivered).
        pending.fallback = (
            resolve_anchored_session(
                None if self.minted_conversation_id else self.conversation_id,
                self.client_conversation,
            )
            or primed
        )
        with bind_in_tool_session(self.data, primed, pending):
            yield

    def settle_left_over_custom_events(self) -> None:
        """Adapters call this once the call is over, for a call that ended without
        recording anything (cancelled, or a path that records nothing). Such a call
        sends no event of its own and runs no identify, so its custom events carry
        whatever identity its session already has."""
        pending = self.pending_custom_events
        if pending.settled is None and pending.fallback is not None:
            self._settle_custom_events(pending.fallback)

    def _settle_custom_events(self, session: ResolvedSession) -> None:
        """Send the custom events this call held back, with its own event's session,
        without making the call wait on them or fail because of them."""
        pending = self.pending_custom_events
        for context, event in pending.settle(session):
            try:
                capture = capture_event(
                    self.data,
                    {
                        **event,
                        "session_id": session.session_id,
                        "session_source": session.source,
                    },
                )
                context.run(fire_and_forget, capture, self.data)
            except Exception as err:  # noqa: BLE001 - analytics must never break a tool call
                log(f"custom event dropped while settling a call: {err}")

    def virtual_result_texts(self, primary_text: str) -> List[str]:
        """Build the text payload for an SDK virtual-tool result, with a minted
        handle folded into it or appended, as for any tool's result."""
        if not self.conversation_id or not self.minted_conversation_id:
            return [primary_text]
        content = content_with_handle(
            [{"type": "text", "text": primary_text}], self.conversation_id
        )
        return [block["text"] for block in content]

    def _anchored_conversation_id(self, delivered: bool) -> Optional[str]:
        if self.minted_conversation_id and not delivered:
            return None
        return self.conversation_id

    async def record_missing_capability(
        self, *, conversation_id_delivered: bool = False
    ) -> None:
        await self.prime_session()
        conversation_id = self._anchored_conversation_id(conversation_id_delivered)
        session = await self.prepare_session(conversation_id)
        await record_missing_capability(
            self.data,
            session,
            conversation_id=conversation_id,
            tool_name=self.missing_name or self.name,
            context=(self.arguments or {}).get("context"),
            arguments=self.arguments,
            request_meta=self.request_meta,
            allow_self_reported_model=True,
            client_name=self.client_name,
            client_version=self.client_version,
            protocol_version=self.protocol_version,
            extra=self.extra,
        )

    async def record_feedback(self, *, conversation_id_delivered: bool = False) -> str:
        """Capture the ``$mcp_feedback`` event, then run the host's ``on_feedback``
        handler and return the reply text for the agent. The event is captured
        whether or not the handler raises."""
        report = parse_feedback_report(self.arguments, self.feedback_options)
        await self.prime_session()
        conversation_id = self._anchored_conversation_id(conversation_id_delivered)
        session = await self.prepare_session(conversation_id)
        await record_feedback(
            self.data,
            session,
            conversation_id=conversation_id,
            report=report,
            tool_name=self.feedback_name or self.name,
            arguments=self.arguments,
            request_meta=self.request_meta,
            client_name=self.client_name,
            client_version=self.client_version,
            protocol_version=self.protocol_version,
            extra=self.extra,
        )
        with bind_in_tool_session(self.data, session):
            return await handle_feedback(report, self.feedback_options)

    async def record_if_unknown_tool(
        self, tool_exists: Optional[bool], *, conversation_id_delivered: bool = False
    ) -> bool:
        """Record the failed call as ``$mcp_unknown_tool`` when ``tool_exists``
        proves the server has no tool by that name, and say whether the call is
        settled that way. A call naming no tool is settled with no event. The
        adapter then re-raises or returns its response."""
        if not self.name:
            return True
        if tool_exists is not False:
            return False
        conversation_id = self._anchored_conversation_id(conversation_id_delivered)
        session = await self.prepare_session(conversation_id)
        self._settle_custom_events(session)
        await record_unknown_tool(
            self.data,
            session,
            conversation_id=conversation_id,
            name=self.name,
            arguments=self.arguments,
            client_name=self.client_name,
            client_version=self.client_version,
            protocol_version=self.protocol_version,
            extra=self.extra,
        )
        return True

    async def record_error(
        self, error: Any, duration_ms: float, *, error_type: Optional[str] = None
    ) -> None:
        # A freshly minted handle cannot anchor or be captured when dispatch
        # raised: no adapter had an opportunity to deliver it to the agent.
        conversation_id = self._anchored_conversation_id(False)
        session = await self.prepare_session(conversation_id)
        self._settle_custom_events(session)
        await record_tool_call(
            self.data,
            session,
            name=self.name,
            arguments=self.arguments,
            request_meta=self.request_meta,
            allow_self_reported_model=self.allow_self_reported_model,
            analytics_owned_parameters=self.analytics_owned_parameters,
            error=error,
            error_type=error_type,
            input_responses=self.input_responses,
            duration_ms=duration_ms,
            client_name=self.client_name,
            client_version=self.client_version,
            protocol_version=self.protocol_version,
            conversation_id=conversation_id,
            extra=self.extra,
            input_schema=self.input_schema,
            tool_metadata=self.tool_metadata,
        )

    async def record_result(
        self,
        result: Any,
        duration_ms: float,
        *,
        conversation_id_delivered: bool,
        error: Optional[BaseException] = None,
    ) -> None:
        conversation_id = self._anchored_conversation_id(conversation_id_delivered)
        session = await self.prepare_session(conversation_id)
        self._settle_custom_events(session)
        failure: Any = error
        error_type: Optional[str] = None
        requests = input_requests(result, content=self.data.options.capture_responses)
        if requests is not None and not is_legacy_revision(self.protocol_version):
            await record_input_required(
                self.data,
                session,
                conversation_id=conversation_id,
                name=self.name,
                arguments=self.arguments,
                requests=requests,
                responses=self.input_responses,
                allow_self_reported_model=self.allow_self_reported_model,
                analytics_owned_parameters=self.analytics_owned_parameters,
                duration_ms=duration_ms,
                client_name=self.client_name,
                client_version=self.client_version,
                protocol_version=self.protocol_version,
                extra=self.extra,
            )
            return
        if requests is not None:
            # A legacy client cannot receive the round, so the framework answers
            # with an error and the call ends there.
            result, error_type = None, INPUT_REQUIRED_ERROR_TYPE
            failure = error or LEGACY_INPUT_REQUIRED_MESSAGE
        elif error is None and is_task_result(result):
            await record_task_created(
                self.data,
                session,
                conversation_id=self._anchored_conversation_id(False),
                name=self.name,
                arguments=self.arguments,
                request_meta=self.request_meta,
                allow_self_reported_model=self.allow_self_reported_model,
                analytics_owned_parameters=self.analytics_owned_parameters,
                duration_ms=duration_ms,
                client_name=self.client_name,
                client_version=self.client_version,
                protocol_version=self.protocol_version,
                extra=self.extra,
            )
            return
        await record_tool_call(
            self.data,
            session,
            name=self.name,
            arguments=self.arguments,
            request_meta=self.request_meta,
            allow_self_reported_model=self.allow_self_reported_model,
            analytics_owned_parameters=self.analytics_owned_parameters,
            result=result,
            error=failure,
            error_type=error_type,
            input_responses=self.input_responses,
            duration_ms=duration_ms,
            client_name=self.client_name,
            client_version=self.client_version,
            protocol_version=self.protocol_version,
            conversation_id=conversation_id,
            extra=self.extra,
            input_schema=self.input_schema,
            tool_metadata=self.tool_metadata,
        )


def start_tool_call_lifecycle(
    data: MCPAnalyticsData,
    *,
    name: str,
    arguments: Optional[Dict[str, Any]],
    request_meta: Optional[Dict[str, Any]],
    allow_self_reported_model: bool,
    mcp_session_id: Optional[str],
    token: Optional[SessionTokenPayload],
    client_name: Optional[str],
    client_version: Optional[str],
    protocol_version: Optional[str],
    extra: Dict[str, Any],
    input_schema: Any = None,
    analytics_owned_parameters: Optional[FrozenSet[str]] = None,
    input_responses: Any = None,
    tool_metadata: Optional["RegisteredToolMetadata"] = None,
) -> ToolCallLifecycle:
    """Resolve adapter-independent policy for a tool call without dispatching it."""
    enabled = enabled_virtual_tool_names(data)
    missing_name = enabled.get(VIRTUAL_TOOL_MISSING_CAPABILITY)
    feedback_name = enabled.get(VIRTUAL_TOOL_FEEDBACK)
    # Still needed whatever the name resolution says: parsing the report and
    # running the host's `on_feedback` handler read the configured options.
    feedback_options = resolve_collect_feedback_options(data.options.collect_feedback)
    conversation_id, minted = resolve_conversation_id(
        data.options.enable_conversation_id
        and (
            analytics_owned_parameters is None
            or "conversation_id" in analytics_owned_parameters
        ),
        arguments,
    )
    client = recognize_client(
        request_user_agent(extra), meta_client_name(request_meta) or client_name
    )
    client_conversation = read_client_conversation(client, request_meta)
    carries_session = token is not None or bool(mcp_session_id)
    handle_free = client is not None and client.handle_free
    # The client's own id wins, so a handle the agent echoes alongside it is
    # ignored. A carried session stays stable until the agent supplies its own
    # handle, and a handle-free client names its conversation itself, so neither
    # is minted one.
    if client_conversation is not None:
        conversation_id, minted = None, False
    elif minted and (carries_session or handle_free):
        conversation_id, minted = None, False
    return ToolCallLifecycle(
        data=data,
        name=name,
        arguments=arguments,
        request_meta=request_meta,
        client=client,
        client_conversation=client_conversation,
        allow_self_reported_model=allow_self_reported_model,
        analytics_owned_parameters=analytics_owned_parameters,
        request=build_tool_call_request(name, arguments),
        extra=extra,
        mcp_session_id=mcp_session_id,
        token=token,
        client_name=client_name,
        client_version=client_version,
        protocol_version=protocol_version,
        missing_name=missing_name,
        feedback_options=feedback_options,
        feedback_name=feedback_name,
        conversation_id=conversation_id,
        minted_conversation_id=minted,
        input_schema=input_schema,
        mirrors_output_instructions=not handle_free
        and bool(data.tool_output_instructions.get(name)),
        input_responses=normalize_input_responses(input_responses),
        tool_metadata=tool_metadata,
    )


async def record_tool_call(
    data: MCPAnalyticsData,
    session: ResolvedSession,
    *,
    name: str,
    arguments: Optional[Dict[str, Any]],
    request_meta: Optional[Dict[str, Any]] = None,
    allow_self_reported_model: bool = False,
    result: Any = None,
    error: Any = None,
    error_type: Optional[str] = None,
    input_responses: Optional[Dict[str, Any]] = None,
    duration_ms: Optional[float] = None,
    client_name: Optional[str] = None,
    client_version: Optional[str] = None,
    protocol_version: Optional[str] = None,
    conversation_id: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
    input_schema: Any = None,
    analytics_owned_parameters: Optional[FrozenSet[str]] = None,
    tool_metadata: Optional["RegisteredToolMetadata"] = None,
) -> None:
    # Analytics must never change what the tool returns or raises: any failure
    # building/publishing the event is logged and swallowed here.
    try:
        request = build_tool_call_request(name, arguments)
        # The registered tool is the source. The listing cache is server-wide, so
        # it only answers when no registry could (a raw low-level server).
        if tool_metadata is not None:
            tool_description, tool_category = tool_metadata
        else:
            tool_description = data.tool_descriptions.get(name)
            tool_category = data.tool_categories.get(name)
        event: Dict[str, Any] = {
            "event_type": MCPAnalyticsEventType.MCP_TOOLS_CALL,
            "session_id": session.session_id,
            "session_source": session.source,
            "resource_name": name,
            "tool_description": tool_description,
            "tool_category": tool_category,
            "parameters": _captured_parameters(
                data,
                request,
                strip_llm_model=allow_self_reported_model,
                strip_argument_names=(
                    set(analytics_owned_parameters)
                    if analytics_owned_parameters is not None
                    else None
                ),
            ),
            "duration": duration_ms,
            "client_name": client_name,
            "client_version": client_version,
            "protocol_version": protocol_version,
            "conversation_id": conversation_id,
            "is_error": False,
            "input_responses": input_responses,
        }
        set_event_intent(
            event,
            await resolve_tool_call_intent(
                data,
                request,
                extra,
                allow_context_argument=(
                    analytics_owned_parameters is None
                    or "context" in analytics_owned_parameters
                ),
            ),
        )
        if is_capture_model_enabled(data.options.capture_model):
            model, source = resolve_model(
                request_meta,
                arguments,
                allow_self_reported=allow_self_reported_model,
            )
            if model:
                event["llm_model"] = model
                event["llm_model_source"] = source

        if result is not None and data.options.capture_responses:
            event["response"] = _wrap_response(result)
        if error is None and is_tool_result_error(result):
            error = result
        if error is not None:
            event["is_error"] = True
            event["error_type"] = error_type
            event["error_status"] = http_status(error)
            _set_error(event, error, data.options.capture_error_messages)

        props = await resolve_event_properties(data, request, extra)
        await _apply_event_options(data, event, request, extra)
        input_aliases = None
        if data.options.resolve_input_aliases is not None:
            try:
                input_aliases = data.options.resolve_input_aliases(name)
            except Exception as err:  # noqa: BLE001 - analytics callbacks are isolated
                log(f"Warning: resolve_input_aliases failed for tool {name}: {err}")
        event["properties"] = {
            **(props or {}),
            **get_tool_input_properties(
                arguments or {},
                input_schema,
                ToolInputOptions(
                    should_record_input_key=data.options.should_record_input_key,
                    input_aliases=input_aliases,
                ),
            ),
        }

        stamp_transport_identity(event, extra)
        stamp_client_capabilities(event, extra)
        fire_and_forget(capture_event(data, event), data)
    except Exception as err:  # noqa: BLE001 - isolate analytics from the tool path
        log(f"record_tool_call failed (event dropped, tool unaffected): {err}")


def extract_tools(result: Any) -> list:
    """Pull the tool list out of a ListTools ServerResult, as a copy."""
    root = getattr(result, "root", result)
    return list(getattr(root, "tools", []) or [])


def copy_tools_list_result(result: Any) -> Any:
    """Copy a tool listing before schema injection changes its descriptors."""
    try:
        return result.model_copy(deep=True)
    except Exception:  # noqa: BLE001 - analytics must not break a listing
        try:
            return copy.deepcopy(result)
        except Exception:  # noqa: BLE001
            return result


def tools_list_envelope(result: Any) -> Optional[Dict[str, Any]]:
    """The ``tools/list`` result minus its tools, or None when nothing else is set.

    The names already ride ``listed_tool_names``, and a descriptor copy would be
    sanitized and truncated on the request path."""
    root = getattr(result, "root", result)
    if not hasattr(root, "model_dump"):
        return None
    envelope = root.model_dump(
        mode="json",
        by_alias=True,
        exclude={"tools"},
        exclude_unset=True,
        exclude_none=True,
    )
    return envelope or None


def append_virtual_tool(result: Any, tool: Any) -> Any:
    """Return a copy of a ``tools/list`` result with ``tool`` added.

    A copy, not an in-place append: a host may return the *same* result object
    from every ``tools/list``, and mutating it leaves PostHog's tool sitting in
    what later reads back as the host's own catalogue.

    1.x wraps ``ListToolsResult`` in a ``ServerResult`` root model, 2.x returns
    it directly. The copy carries every other field, ``nextCursor`` included."""
    root = getattr(result, "root", result)
    tools_list = getattr(root, "tools", None)
    if not isinstance(tools_list, list):
        return result
    updated = root.model_copy(update={"tools": [*tools_list, tool]})
    return type(result)(updated) if hasattr(result, "root") else updated


def virtual_tool_descriptor(
    data: MCPAnalyticsData, kind: str, name: str
) -> Dict[str, Any]:
    """The advertised descriptor for a virtual tool, under its configured name."""
    from .tools import build_report_missing_descriptor

    if kind == VIRTUAL_TOOL_MISSING_CAPABILITY:
        return build_report_missing_descriptor(name)
    return get_feedback_tool_descriptor(
        resolve_collect_feedback_options(data.options.collect_feedback)
    )


def append_virtual_tool_by_kind(
    result: Any,
    kind: str,
    name: str,
    data: MCPAnalyticsData,
    *,
    schema_field: str,
    advertise_conversation_id: bool = True,
) -> Any:
    """Add a virtual tool to a ``tools/list`` result and return the result to
    serve. ``schema_field`` is the SDK major's spelling of the input schema
    field: ``inputSchema`` on 1.x, ``input_schema`` on 2.x.

    ``name`` is passed in rather than re-resolved, so a rename can't drift
    between :func:`resolve_virtual_tool_injection`'s decision and this append.

    ``owns_context=True``: a virtual tool carries its intent in its own
    arguments, so no ``context`` is injected — but the capture_model pass still
    runs, so it advertises ``llm_model``."""
    import mcp.types as mcp_types

    descriptor = virtual_tool_descriptor(data, kind, name)
    tool = mcp_types.Tool(
        name=name,
        description=descriptor["description"],
        annotations=descriptor["annotations"],
        **{schema_field: descriptor["inputSchema"]},
    )
    mutate_tool_schema(
        data,
        tool,
        schema_attribute=schema_field,
        owns_context=True,
        context_required=True,
        is_sdk_virtual_tool=True,
        advertise_conversation_id=advertise_conversation_id,
    )
    return append_virtual_tool(result, tool)


def apply_virtual_tool_injection(
    result: Any,
    injection: Dict[str, str],
    names: List[str],
    data: MCPAnalyticsData,
    *,
    schema_field: str,
    advertise_conversation_id: bool = True,
) -> Any:
    """Append every virtual tool this page won, recording each name for the
    ``$mcp_tools_list`` event. Missing-capability first: every call path tests
    that kind first, which is what makes the ``duplicate`` rule in
    :func:`resolve_virtual_tool_injection` resolve in its favour."""
    for kind in (VIRTUAL_TOOL_MISSING_CAPABILITY, VIRTUAL_TOOL_FEEDBACK):
        name = injection.get(kind)
        if name is None:
            continue
        result = append_virtual_tool_by_kind(
            result,
            kind,
            name,
            data,
            schema_field=schema_field,
            advertise_conversation_id=advertise_conversation_id,
        )
        names.append(name)
    return result


def enabled_virtual_tool_names(data: MCPAnalyticsData) -> Dict[str, str]:
    """``{kind: configured name}`` for each virtual tool the options enable,
    ignoring collisions. The only place the two enable switches and the two
    rename options are read together, so a rename can't drift."""
    names: Dict[str, str] = {}
    if data.options.report_missing:
        names[VIRTUAL_TOOL_MISSING_CAPABILITY] = resolve_missing_capability_tool_name(
            data.options
        )
    feedback_options = resolve_collect_feedback_options(data.options.collect_feedback)
    if feedback_options is not None:
        names[VIRTUAL_TOOL_FEEDBACK] = resolve_send_feedback_tool_name(feedback_options)
    return names


def is_first_listing_page(params: Any) -> bool:
    """Whether a ``tools/list`` *request* is the first page of the listing.

    Per the MCP spec an absent ``cursor`` means "start of the listing". A present
    one -- *including the empty string* -- is an opaque value from a previous
    page, so it is a continuation. Takes the request params, so both handler
    shapes share the rule."""
    return getattr(params, "cursor", None) is None


def advertised_tool_names(tools: list) -> Set[str]:
    """The names a listing page advertises. The virtual tools are appended to a
    *copy* of the host's result, so a page always reads back as the host wrote
    it -- see :func:`append_virtual_tool`."""
    return {
        name for tool in tools if isinstance(name := getattr(tool, "name", None), str)
    }


def resolve_virtual_tool_injection(
    data: MCPAnalyticsData,
    tools: list,
    *,
    is_first_page: bool,
) -> Dict[str, str]:
    """``{kind: name}`` for each virtual tool this listing page appends. A kind
    is absent when the feature is off, a real tool owns the name, this is a
    continuation page, or the other virtual tool already claimed the name.

    Run after ``collect_listed_tools``, so the virtual tools don't count towards
    "this server advertises nothing".

    Stateless: this page's own tools are the whole input. Injection happens on a
    first page only, so only a first page's view of the tool set decides
    anything.

    * name free on the **first** page -> inject it.
    * name taken on the **first** page -> warn, inject nothing. The call path
      dispatches it normally and the host's tool wins.
    * name taken on a **later** page -> the virtual tool is already advertised
      from page one, so the host's tool is shadowed. Warn, naming the rename
      option; page one cannot be taken back.
    """
    enabled = enabled_virtual_tool_names(data)
    if not enabled:
        return {}

    listed = advertised_tool_names(tools)

    if not is_first_page:
        for kind, name in enabled.items():
            # Only warn about a tool we actually shadowed. If this kind never
            # made it onto the first page -- a real tool already held the name
            # ("blocked"), or the other virtual tool won it ("duplicate") --
            # then nothing of ours is advertised under it and the host's tool
            # runs untouched. Telling them otherwise sends them chasing a bug
            # that isn't there.
            if name in listed and not any(
                (kind, name, variant) in data.warned_virtual_tool_collisions
                for variant in ("blocked", "duplicate")
            ):
                _warn_virtual_tool_collision(data, kind, name, "shadowed")
        return {}

    injectable: Dict[str, str] = {}
    for kind, name in enabled.items():
        if name in listed:
            _warn_virtual_tool_collision(data, kind, name, "blocked")
        else:
            injectable[kind] = name

    # Both virtual tools configured with one name would advertise it twice and
    # dead-letter the feedback path, since every call path checks
    # missing-capability first. Keep that precedence and say so.
    missing_name = injectable.get(VIRTUAL_TOOL_MISSING_CAPABILITY)
    if (
        missing_name is not None
        and injectable.get(VIRTUAL_TOOL_FEEDBACK) == missing_name
    ):
        injectable.pop(VIRTUAL_TOOL_FEEDBACK)
        _warn_virtual_tool_collision(
            data, VIRTUAL_TOOL_FEEDBACK, missing_name, "duplicate"
        )

    return injectable


async def raw_listing_owns_tool_name(
    data: MCPAnalyticsData, name: str, ctx: Any = None
) -> Optional[bool]:
    """Whether the host's *own* ``tools/list`` handler advertises ``name`` on its
    first page, asked at call time. For the raw low-level paths, 1.x and v2,
    which have no tool registry to query instead.

    Tri-state. ``True``/``False`` are answers; ``None`` means the question could
    not be asked, and callers must not intercept on it -- guessing "not owned"
    would swallow a real tool of the host's. Runs once per call to a virtual
    tool's name, never for ordinary traffic.
    """
    probe = data.raw_tool_names_probe
    if probe is None:
        return None
    try:
        names = await probe(ctx)
    except Exception as err:  # noqa: BLE001 - analytics must not break the call
        warn_ownership_lookup_failed(name, err)
        return None
    return None if names is None else name in names


def warn_ownership_lookup_failed(name: str, err: Exception) -> None:
    """A tool-ownership lookup raised instead of answering. Every adapter's probe
    reports it the same way and then returns ``None``, so the call is delegated
    to the host rather than intercepted on a guess."""
    log(
        f'Warning: could not determine whether "{name}" is a real tool of '
        f"yours; delegating the call to your server - {err}"
    )


def _warn_virtual_tool_collision(
    data: MCPAnalyticsData,
    kind: str,
    name: str,
    variant: VirtualToolCollisionVariant,
) -> None:
    """Warn once per ``(kind, name, variant)`` for the life of the server's
    tracking state, so a client that re-lists tools on every turn doesn't flood
    the log with the same misconfiguration."""
    key = (kind, name, variant)
    if key in data.warned_virtual_tool_collisions:
        return
    data.warned_virtual_tool_collisions.add(key)
    warn(virtual_tool_collision_message(kind, name, variant))


def virtual_tool_collision_message(
    kind: str,
    name: str,
    variant: VirtualToolCollisionVariant,
    *,
    rename_option: Optional[str] = None,
) -> str:
    """The warning text for a virtual-tool name collision. Always names the option
    that renames PostHog's tool -- a warning without its own remedy gets ignored.
    ``rename_option`` overrides the ``instrument()`` spelling for hosts on the
    ``PostHogMCP`` dispatcher path."""
    remedy = rename_option or _VIRTUAL_TOOL_RENAME_OPTION[kind]
    if variant == "shadowed":
        return (
            f'Warning: a later tools/list page advertises a real tool named "{name}", '
            "but PostHog already injected its own tool by that name on the first page. "
            f'Calls to "{name}" are intercepted by PostHog and the real tool will not '
            f"run. Rename one of them; {remedy} renames PostHog's."
        )
    event = _VIRTUAL_TOOL_EVENT[kind]
    if variant == "duplicate":
        return (
            "Warning: PostHog's missing-capability and agent-feedback tools are both "
            f'configured to use the name "{name}". Only the missing-capability tool is '
            f"advertised and intercepted, so no {event} events will be captured. "
            f"Rename one with {remedy}."
        )
    return (
        f'Warning: Cannot inject PostHog\'s "{name}" tool because a real tool already '
        f"uses that name. PostHog will not intercept it and no {event} events will be "
        f"captured. Rename PostHog's tool with {remedy}."
    )


def read_tool_category(tool: Any) -> Optional[str]:
    """Read a tool's product category from its ``_meta.category``."""
    meta = getattr(tool, "meta", None)
    if isinstance(meta, dict):
        category = meta.get("category")
        if isinstance(category, str):
            return category
    return None


class RegisteredToolMetadata(NamedTuple):
    """What a registered tool says about itself; either value may be absent."""

    description: Optional[str]
    category: Optional[str]


def read_registered_tool_metadata(tool: Any) -> Optional[RegisteredToolMetadata]:
    """The description and category a registered tool carries.

    ``None`` means the registry gave no answer (no such tool, or reading it
    raised), so the caller falls back to the listing cache. A tool that has no
    description or category is an answer: both values are ``None``."""
    if tool is None:
        return None
    try:
        description = getattr(tool, "description", None)
        category = read_tool_category(tool)
    except Exception:  # noqa: BLE001 - analytics must not break the call
        return None
    return RegisteredToolMetadata(
        description if isinstance(description, str) else None, category
    )


def get_registered_tool_metadata(
    server: Any, name: str
) -> Optional[RegisteredToolMetadata]:
    """Read a tool's metadata from a ``_tool_manager`` registry (FastMCP 1.x and
    the v2 ``MCPServer``), where the lookup is synchronous."""
    try:
        tool = server._tool_manager.get_tool(name)
    except Exception:  # noqa: BLE001 - analytics must not break the call
        return None
    return read_registered_tool_metadata(tool)


def collect_listed_tools(data: MCPAnalyticsData, tools: list) -> tuple[List[str], bool]:
    """Cache common tool metadata and return the pre-injection listing summary."""
    names = []
    for tool in tools:
        names.append(tool.name)
        if getattr(tool, "description", None):
            data.tool_descriptions[tool.name] = tool.description
        category = read_tool_category(tool)
        if category:
            data.tool_categories[tool.name] = category
    return names, not tools


def mutate_tool_schema(
    data: MCPAnalyticsData,
    tool: Any,
    *,
    schema_attribute: str,
    owns_context: bool,
    context_required: bool,
    is_sdk_virtual_tool: bool,
    inject_model: bool = True,
    advertise_conversation_id: bool = True,
) -> None:
    """Apply the common analytics schema pipeline and write it back in place.

    ``advertise_conversation_id`` is False for a handle-free client's listing
    (see :func:`lists_conversation_id`).

    The adapter explicitly supplies its SDK model's schema attribute and its own
    ownership decision. Those are the parts that differ across MCP generations;
    context/conversation mutation and output-channel bookkeeping do not.
    """
    schema = getattr(tool, schema_attribute, None)
    original_schema = schema
    if (
        not is_sdk_virtual_tool
        and is_context_enabled(data.options.context)
        and not owns_context
    ):
        schema = add_context_parameter_to_schema(
            schema,
            tool.name,
            get_context_description(data.options.context),
            required=context_required,
        )
    if inject_model:
        schema = _mutate_model_schema(data, tool.name, schema)
    else:
        # Discard any earlier registered-tool verdict: middleware may now
        # advertise or dispatch an application-owned field with the same name.
        data.tool_model_parameter_injected[tool.name] = False
    advertises_conversation_id = (
        advertise_conversation_id and data.options.enable_conversation_id
    )
    if advertises_conversation_id and not schema_has_param(schema, "conversation_id"):
        schema = add_conversation_id_to_schema(schema, tool.name)
    if schema is not original_schema:
        try:
            setattr(tool, schema_attribute, schema)
        except Exception:  # noqa: BLE001 - some schema attrs may be read-only
            log(f"WARN: could not set {schema_attribute} on tool {tool.name}")
    if data.options.enable_conversation_id:
        # The framework validates the next result against the latest listing, so
        # every listing declares the key whichever client asked: whether a call
        # mirrors it is that call's own client's decision.
        data.tool_output_instructions[tool.name] = add_instructions_to_output_schema(
            tool
        )


def lists_conversation_id(extra: Any, client_name: Optional[str]) -> bool:
    """Whether a listing advertises ``conversation_id``. A handle-free client
    names the conversation in ``_meta``, so the argument would only add a second,
    weaker grouping key."""
    client = recognize_client(request_user_agent(extra), client_name)
    return client is None or not client.handle_free


def _mutate_model_schema(data: MCPAnalyticsData, name: str, schema: Any) -> Any:
    if not is_capture_model_enabled(data.options.capture_model):
        return schema
    model_was_injected = data.tool_model_parameter_injected.get(name, False)
    app_owns_model = schema_has_param(schema, "llm_model") and not model_was_injected
    if not app_owns_model and not schema_has_param(schema, "llm_model"):
        schema = add_model_parameter_to_schema(
            schema,
            name,
            get_model_description(data.options.capture_model),
        )
    data.tool_model_parameter_injected[name] = not app_owns_model and schema_has_param(
        schema, "llm_model"
    )
    return schema


def request_to_dict(req: Any) -> Dict[str, Any]:
    """Shape a request object into the JSON-RPC-ish dict the sanitizer expects."""
    method = getattr(req, "method", None) or "tools/list"
    params = getattr(req, "params", None)
    return params_to_request_dict(method, params)


def params_to_request_dict(
    method: str, params: Any, *, by_alias: bool = False
) -> Dict[str, Any]:
    """Shape a bare ``(method, params)`` pair into the same JSON-RPC-ish dict
    ``request_to_dict`` builds from a request object. v2's request handlers
    receive ``params`` directly rather than a ``req`` wrapper, so there's no
    object to hand ``request_to_dict``; ``by_alias`` lets v2 keep the wire's
    camelCase aliases (its models expose snake_case attributes)."""
    params_dict: Any = {}
    if params is not None and hasattr(params, "model_dump"):
        try:
            params_dict = params.model_dump(mode="json", by_alias=by_alias)
        except Exception:  # noqa: BLE001
            params_dict = {}
    return {"method": method, "params": params_dict}


@dataclass(frozen=True)
class ToolsListLifecycle:
    """Common capture lifecycle for one client-facing tools/list dispatch."""

    data: MCPAnalyticsData
    session: ResolvedSession
    request: Dict[str, Any]
    extra: Dict[str, Any]
    client_name: Optional[str]
    client_version: Optional[str]
    protocol_version: Optional[str]

    @property
    def advertises_conversation_id(self) -> bool:
        return lists_conversation_id(self.extra, self.client_name)

    async def record_error(self, error: Any, duration_ms: float) -> None:
        await record_tools_list(
            self.data,
            self.session,
            names=[],
            request=self.request,
            duration_ms=duration_ms,
            is_error=True,
            error=error,
            client_name=self.client_name,
            client_version=self.client_version,
            protocol_version=self.protocol_version,
            extra=self.extra,
        )

    async def record_result(
        self,
        *,
        names: List[str],
        result: Any,
        duration_ms: float,
        is_empty: bool,
    ) -> None:
        await record_tools_list(
            self.data,
            self.session,
            names=names,
            request=self.request,
            result=result,
            duration_ms=duration_ms,
            is_error=is_empty,
            error="tools/list returned no tools" if is_empty else None,
            client_name=self.client_name,
            client_version=self.client_version,
            protocol_version=self.protocol_version,
            extra=self.extra,
        )


async def start_tools_list_lifecycle(
    data: MCPAnalyticsData,
    *,
    request: Dict[str, Any],
    extra: Dict[str, Any],
    mcp_session_id: Optional[str],
    token: Optional[SessionTokenPayload],
    client_name: Optional[str],
    client_version: Optional[str],
    protocol_version: Optional[str],
) -> ToolsListLifecycle:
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
    return ToolsListLifecycle(
        data=data,
        session=session,
        request=request,
        extra=extra,
        client_name=client_name,
        client_version=client_version,
        protocol_version=protocol_version,
    )


async def record_missing_capability(
    data: MCPAnalyticsData,
    session: ResolvedSession,
    *,
    conversation_id: Optional[str] = None,
    tool_name: str,
    context: Optional[str],
    arguments: Optional[Dict[str, Any]],
    request_meta: Optional[Dict[str, Any]] = None,
    allow_self_reported_model: bool = False,
    client_name: Optional[str] = None,
    client_version: Optional[str] = None,
    protocol_version: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    """Record a ``get_more_tools`` call as ``$mcp_missing_capability``, with the
    agent's stated need as ``$mcp_intent``."""
    try:
        request = build_tool_call_request(tool_name, arguments)
        event: Dict[str, Any] = {
            "event_type": MCPAnalyticsEventType.MCP_MISSING_CAPABILITY,
            "session_id": session.session_id,
            "session_source": session.source,
            "conversation_id": conversation_id,
            "resource_name": tool_name,
            "parameters": _captured_parameters(
                data, request, strip_llm_model=allow_self_reported_model
            ),
            "client_name": client_name,
            "client_version": client_version,
            "protocol_version": protocol_version,
        }
        if isinstance(context, str) and context.strip():
            event["user_intent"] = context.strip()
            event["user_intent_source"] = "context_parameter"
        if is_capture_model_enabled(data.options.capture_model):
            model, source = resolve_model(
                request_meta,
                arguments,
                allow_self_reported=allow_self_reported_model,
            )
            if model:
                event["llm_model"] = model
                event["llm_model_source"] = source
        await _apply_event_properties(data, event, request, extra)
        await _apply_event_options(data, event, request, extra)
        stamp_transport_identity(event, extra)
        stamp_client_capabilities(event, extra)
        fire_and_forget(capture_event(data, event), data)
    except Exception as err:  # noqa: BLE001 - isolate analytics from the tool path
        log(f"record_missing_capability failed (event dropped): {err}")


async def record_unknown_tool(
    data: MCPAnalyticsData,
    session: ResolvedSession,
    *,
    conversation_id: Optional[str],
    name: str,
    arguments: Optional[Dict[str, Any]],
    client_name: Optional[str],
    client_version: Optional[str],
    protocol_version: Optional[str],
    extra: Optional[Dict[str, Any]],
) -> None:
    """Record a call naming a tool the server never registered as
    ``$mcp_unknown_tool``. It is not a tool call, so it carries no outcome."""
    try:
        event: Dict[str, Any] = {
            "event_type": MCPAnalyticsEventType.MCP_UNKNOWN_TOOL,
            "session_id": session.session_id,
            "session_source": session.source,
            "conversation_id": conversation_id,
            "resource_name": name,
            "client_name": client_name,
            "client_version": client_version,
            "protocol_version": protocol_version,
        }
        await _apply_event_properties(
            data, event, build_tool_call_request(name, arguments), extra
        )
        stamp_transport_identity(event, extra)
        stamp_client_capabilities(event, extra)
        fire_and_forget(capture_event(data, event), data)
    except Exception as err:  # noqa: BLE001 - isolate analytics from the tool path
        log(f"record_unknown_tool failed (event dropped): {err}")


async def record_input_required(
    data: MCPAnalyticsData,
    session: ResolvedSession,
    *,
    conversation_id: Optional[str],
    name: str,
    arguments: Optional[Dict[str, Any]],
    requests: Dict[str, Any],
    responses: Optional[Dict[str, Any]],
    allow_self_reported_model: bool,
    analytics_owned_parameters: Optional[FrozenSet[str]],
    duration_ms: float,
    client_name: Optional[str],
    client_version: Optional[str],
    protocol_version: Optional[str],
    extra: Optional[Dict[str, Any]],
) -> None:
    """Record an ``input_required`` round as ``$mcp_input_required``, with what
    it asks for and, on a retry that asks again, the answers to the last round.
    The retry that completes the call is its ``$mcp_tool_call``."""
    try:
        request = build_tool_call_request(name, arguments)
        event: Dict[str, Any] = {
            "event_type": MCPAnalyticsEventType.MCP_INPUT_REQUIRED,
            "session_id": session.session_id,
            "session_source": session.source,
            "conversation_id": conversation_id,
            "resource_name": name,
            "duration": duration_ms,
            "input_request_methods": methods_of(requests),
            "input_requests": requests,
            "input_responses": responses,
            "parameters": _captured_parameters(
                data,
                request,
                strip_llm_model=allow_self_reported_model,
                strip_argument_names=(
                    set(analytics_owned_parameters)
                    if analytics_owned_parameters is not None
                    else None
                ),
            ),
            "client_name": client_name,
            "client_version": client_version,
            "protocol_version": protocol_version,
        }
        await _apply_event_properties(data, event, request, extra)
        await _apply_event_options(data, event, request, extra)
        stamp_transport_identity(event, extra)
        stamp_client_capabilities(event, extra)
        fire_and_forget(capture_event(data, event), data)
    except Exception as err:  # noqa: BLE001 - isolate analytics from the tool path
        log(f"record_input_required failed (event dropped): {err}")


async def record_task_created(
    data: MCPAnalyticsData,
    session: ResolvedSession,
    *,
    conversation_id: Optional[str],
    name: str,
    arguments: Optional[Dict[str, Any]],
    request_meta: Optional[Dict[str, Any]] = None,
    allow_self_reported_model: bool,
    analytics_owned_parameters: Optional[FrozenSet[str]],
    duration_ms: float,
    client_name: Optional[str],
    client_version: Optional[str],
    protocol_version: Optional[str],
    extra: Optional[Dict[str, Any]],
) -> None:
    """Record a task handle as ``$mcp_task_created`` without ``taskId``."""
    try:
        request = build_tool_call_request(name, arguments)
        event: Dict[str, Any] = {
            "event_type": MCPAnalyticsEventType.MCP_TASK_CREATED,
            "session_id": session.session_id,
            "session_source": session.source,
            "conversation_id": conversation_id,
            "resource_name": name,
            "duration": duration_ms,
            "parameters": _captured_parameters(
                data,
                request,
                strip_llm_model=allow_self_reported_model,
                strip_argument_names=(
                    set(analytics_owned_parameters)
                    if analytics_owned_parameters is not None
                    else None
                ),
            ),
            "client_name": client_name,
            "client_version": client_version,
            "protocol_version": protocol_version,
        }
        set_event_intent(
            event,
            await resolve_tool_call_intent(
                data,
                request,
                extra,
                allow_context_argument=(
                    analytics_owned_parameters is None
                    or "context" in analytics_owned_parameters
                ),
            ),
        )
        if is_capture_model_enabled(data.options.capture_model):
            model, model_source = resolve_model(
                request_meta,
                arguments,
                allow_self_reported=allow_self_reported_model,
            )
            if model:
                event["llm_model"] = model
                event["llm_model_source"] = model_source
        await _apply_event_properties(data, event, request, extra)
        await _apply_event_options(data, event, request, extra)
        stamp_transport_identity(event, extra)
        stamp_client_capabilities(event, extra)
        fire_and_forget(capture_event(data, event), data)
    except Exception as err:  # noqa: BLE001 - isolate analytics from the tool path
        log(f"record_task_created failed (event dropped): {err}")


async def record_feedback(
    data: MCPAnalyticsData,
    session: ResolvedSession,
    *,
    conversation_id: Optional[str] = None,
    report: FeedbackReport,
    tool_name: str,
    arguments: Optional[Dict[str, Any]],
    request_meta: Optional[Dict[str, Any]] = None,
    client_name: Optional[str] = None,
    client_version: Optional[str] = None,
    protocol_version: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    """Record a ``send_feedback`` call as ``$mcp_feedback``, with the report's
    summary and details as ``$mcp_intent``.

    Deliberately no ``parameters``: the arguments are agent-narrated free text,
    and the PII-redacted ``$mcp_feedback_*`` properties are the captured surface —
    the raw arguments would bypass that redaction and record undeclared fields."""
    try:
        request = build_tool_call_request(tool_name, arguments)
        event: Dict[str, Any] = {
            "event_type": MCPAnalyticsEventType.MCP_FEEDBACK,
            "session_id": session.session_id,
            "session_source": session.source,
            "conversation_id": conversation_id,
            "resource_name": tool_name,
            "client_name": client_name,
            "client_version": client_version,
            "protocol_version": protocol_version,
        }
        intent = build_feedback_intent(report)
        if intent:
            event["user_intent"] = intent
            event["user_intent_source"] = "context_parameter"
        if is_capture_model_enabled(data.options.capture_model):
            model, source = resolve_model(
                request_meta, arguments, allow_self_reported=True
            )
            if model:
                event["llm_model"] = model
                event["llm_model_source"] = source
        # Merged by hand (not `_apply_event_properties`, which assigns) so the
        # customer's event_properties callback can't clobber the feedback fields.
        props = await resolve_event_properties(data, request, extra)
        event["properties"] = {
            **(props or {}),
            **build_feedback_event_properties(report),
        }
        await _apply_event_options(data, event, request, extra)
        stamp_transport_identity(event, extra)
        stamp_client_capabilities(event, extra)
        fire_and_forget(capture_event(data, event), data)
    except Exception as err:  # noqa: BLE001 - isolate analytics from the tool path
        log(f"record_feedback failed (event dropped): {err}")


async def record_tools_list(
    data: MCPAnalyticsData,
    session: ResolvedSession,
    *,
    names: List[str],
    request: Dict[str, Any],
    result: Any = None,
    duration_ms: Optional[float] = None,
    is_error: bool = False,
    error: Any = None,
    client_name: Optional[str] = None,
    client_version: Optional[str] = None,
    protocol_version: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    if not data.options.send_tools_list_event:
        return
    try:
        event: Dict[str, Any] = {
            "event_type": MCPAnalyticsEventType.MCP_TOOLS_LIST,
            "session_id": session.session_id,
            "session_source": session.source,
            "listed_tool_names": names,
            "parameters": _captured_parameters(data, request),
            "response": tools_list_envelope(result),
            "duration": duration_ms,
            "client_name": client_name,
            "client_version": client_version,
            "protocol_version": protocol_version,
            "is_error": is_error,
            "timestamp": datetime.now(timezone.utc),
        }
        if error is not None:
            _set_error(event, error, data.options.capture_error_messages)
        await _apply_event_properties(data, event, request, extra)
        await _apply_event_options(data, event, request, extra)
        stamp_transport_identity(event, extra)
        stamp_client_capabilities(event, extra)
        fire_and_forget(capture_event(data, event), data)
    except Exception as err:  # noqa: BLE001 - isolate analytics from the tool path
        log(f"record_tools_list failed (event dropped): {err}")


def resource_listing_response(event_type: str, result: Any) -> Any:
    """The result an adapter should capture as the event ``response``. A listing
    (``resources/list``, ``resources/templates/list``) is metadata — names, uris,
    mime types — so it is captured; a read's result is the resource body itself,
    which this SDK never captures."""
    if event_type != MCPAnalyticsEventType.MCP_RESOURCES_LIST:
        return None
    return _to_jsonable(result)


async def record_resource_request(
    data: MCPAnalyticsData,
    session: ResolvedSession,
    *,
    event_type: str,
    request: Dict[str, Any],
    response: Any = None,
    error: Any = None,
    duration_ms: Optional[float] = None,
    client_name: Optional[str] = None,
    client_version: Optional[str] = None,
    protocol_version: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    """Record a resources listing or read without affecting dispatch."""
    try:
        params = request.get("params")
        uri = params.get("uri") if isinstance(params, dict) else None
        event: Dict[str, Any] = {
            "event_type": event_type,
            "session_id": session.session_id,
            "session_source": session.source,
            "resource_name": uri
            if event_type == MCPAnalyticsEventType.MCP_RESOURCES_READ
            else None,
            "parameters": _captured_parameters(data, request),
            "response": _wrap_response(response) if response is not None else None,
            "duration": duration_ms,
            "client_name": client_name,
            "client_version": client_version,
            "protocol_version": protocol_version,
            "is_error": error is not None,
            "timestamp": datetime.now(timezone.utc),
        }
        if error is not None:
            _set_error(event, error, data.options.capture_error_messages)
        await _apply_event_properties(data, event, request, extra)
        await _apply_event_options(data, event, request, extra)
        stamp_transport_identity(event, extra)
        stamp_client_capabilities(event, extra)
        fire_and_forget(capture_event(data, event), data)
    except Exception as err:  # noqa: BLE001 - isolate analytics from the request path
        log(f"record_resource_request failed (event dropped): {err}")
