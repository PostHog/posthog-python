"""PostHog LLM Analytics processor for the Claude Agent SDK.

Wraps claude_agent_sdk.query() to automatically emit $ai_generation,
$ai_span, and $ai_trace events to PostHog.
"""

import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Union

try:
    from claude_agent_sdk import (
        AssistantMessage,
        ResultMessage,
        ToolUseBlock,
        UserMessage,
    )
    from claude_agent_sdk import query as original_query
    from claude_agent_sdk.types import ClaudeAgentOptions, StreamEvent
except ImportError:
    raise ModuleNotFoundError(
        "Please install the Claude Agent SDK to use this feature: 'pip install claude-agent-sdk'"
    )

from posthog.ai.claude_agent_sdk.formatting import (
    _append_assistant_output,
    _format_user_input,
    format_assistant_blocks as format_assistant_blocks,
    format_tool_result_content as format_tool_result_content,
)
from posthog.ai.media import ensure_serializable as _ensure_serializable
from posthog.ai.utils import (
    _ai_event_options,
    _capture_processor_event,
    _format_tool_error,
    _resolve_ai_client,
    _resolve_distinct_id,
    _user_distinct_id,
    finalize_ai_content,
    with_privacy_mode as _with_privacy_mode,
)
from posthog.client import Client

log = logging.getLogger("posthog")


@dataclass
class _GenerationData:
    """Data accumulated for a single LLM generation (one API call)."""

    model: Optional[str] = None
    # None when the provider never reported a count: absent means unknown,
    # 0 is a report of nothing.
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    cache_read_input_tokens: Optional[int] = None
    cache_creation_input_tokens: Optional[int] = None
    web_search_count: Optional[int] = None
    raw_usage: Optional[Dict[str, Any]] = None
    start_time: float = 0.0
    end_time: float = 0.0
    span_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    stop_reason: Optional[str] = None


@dataclass
class _PendingToolSpan:
    """A tool span waiting for its ToolResultBlock."""

    properties: Dict[str, Any]
    start_time: float
    distinct_id: Any
    groups: Dict[str, Any]
    extra_options: Optional[Dict[str, Any]] = None
    privacy: bool = False
    # The raw tool input and result. Content properties are built from them
    # when the span is sent, so privacy and media capture settings changed
    # while the tool ran still apply.
    tool_input: Any = None
    result: Any = None


class _GenerationTracker:
    """Tracks StreamEvent boundaries to reconstruct per-generation metrics.

    Each message_start -> message_stop cycle in the Anthropic streaming protocol
    represents one API call (one generation).
    """

    def __init__(self) -> None:
        self._current: Optional[_GenerationData] = None
        self._completed: List[_GenerationData] = []
        self._last_model: Optional[str] = None
        self._received_stream_events: bool = False

    def process_stream_event(self, event: "StreamEvent") -> None:
        self._received_stream_events = True
        raw = event.event
        event_type = raw.get("type")

        if event_type == "message_start":
            self._current = _GenerationData(start_time=time.time())
            message = raw.get("message", {})
            self._current.model = message.get("model")
            usage = message.get("usage", {})
            self._current.input_tokens = usage.get("input_tokens")
            self._current.output_tokens = usage.get("output_tokens")
            self._current.cache_read_input_tokens = usage.get("cache_read_input_tokens")
            self._current.cache_creation_input_tokens = usage.get(
                "cache_creation_input_tokens"
            )
            self._current.raw_usage = dict(usage)

        elif event_type == "message_delta" and self._current is not None:
            usage = raw.get("usage", {})
            self._current.raw_usage = {**(self._current.raw_usage or {}), **usage}
            # message_delta usage is cumulative: output tokens, and with server
            # tools (web search, ...) the input and cache counts grow past the
            # message_start values. Keep the larger count; a field the delta
            # omits keeps the message_start value.
            if usage.get("output_tokens"):
                self._current.output_tokens = usage["output_tokens"]
            for field_name in (
                "input_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            ):
                delta_value = usage.get(field_name)
                current_value = getattr(self._current, field_name)
                if isinstance(delta_value, int) and delta_value > (current_value or 0):
                    setattr(self._current, field_name, delta_value)
            server_tool_use = usage.get("server_tool_use") or {}
            web_search_requests = server_tool_use.get("web_search_requests")
            if isinstance(web_search_requests, int) and web_search_requests > 0:
                self._current.web_search_count = web_search_requests
            # Extract stop reason from message_delta
            delta_stop_reason = raw.get("delta", {}).get("stop_reason")
            if delta_stop_reason is not None:
                self._current.stop_reason = delta_stop_reason

        elif event_type == "message_stop" and self._current is not None:
            self._current.end_time = time.time()
            self._completed.append(self._current)
            self._last_model = self._current.model
            self._current = None

    def set_model(self, model: str) -> None:
        self._last_model = model

    @property
    def last_model(self) -> Optional[str]:
        return self._last_model

    def has_completed_generation(self) -> bool:
        return len(self._completed) > 0

    def pop_generation(self) -> _GenerationData:
        return self._completed.pop(0)

    def has_pending(self) -> bool:
        return self._current is not None

    @property
    def generation_count(self) -> int:
        return len(self._completed)

    @property
    def current_span_id(self) -> Optional[str]:
        """Span ID of the generation currently in progress (before message_stop)."""
        return self._current.span_id if self._current else None

    @property
    def had_any_stream_events(self) -> bool:
        """Whether we received any StreamEvents at all."""
        return self._received_stream_events


class PostHogClaudeAgentProcessor:
    """Wraps claude_agent_sdk.query() to emit PostHog LLM analytics events.

    Emits:
    - $ai_generation: one per Anthropic API call (reconstructed from StreamEvents)
    - $ai_span: one per tool use (ToolUseBlock in AssistantMessage), emitted
      when its ToolResultBlock arrives so it carries the result, error flag
      and latency
    - $ai_trace: one per query() call (on ResultMessage)
    """

    def __init__(
        self,
        client: Optional[Client] = None,
        distinct_id: Optional[
            Union[str, Callable[["ResultMessage"], Optional[str]]]
        ] = None,
        privacy_mode: bool = False,
        groups: Optional[Dict[str, Any]] = None,
        properties: Optional[Dict[str, Any]] = None,
        options: Optional[Dict[str, Any]] = None,
    ):
        """
        Initialize a Claude Agent SDK query processor.

        Args:
            client: Optional PostHog client. Uses the default client when omitted.
            distinct_id: Optional distinct ID for emitted events, or a callable
                that receives a ``ResultMessage`` and returns one.
            privacy_mode: Whether to redact captured inputs, outputs, and tool data.
            groups: Optional PostHog groups to associate with emitted events.
            properties: Additional properties included on emitted AI events.
            options: Capture options for emitted AI events, such as
                ``{"cookieless_mode": True}``. They win over a query's
                ``posthog_options``, context options and ``super_options``. An
                event without a distinct ID always sends
                ``process_person_profile: False``.
        """
        self._client = _resolve_ai_client(client)
        self._distinct_id = distinct_id
        self._privacy_mode = privacy_mode
        self._groups = groups or {}
        self._properties = properties or {}
        self._options = _ai_event_options(options)

    def _get_distinct_id(
        self, result: Optional["ResultMessage"] = None
    ) -> Optional[str]:
        if callable(self._distinct_id):
            if result:
                val = self._distinct_id(result)
                if _user_distinct_id(val) is not None:
                    return str(val)
            return None
        elif _user_distinct_id(self._distinct_id) is not None:
            return str(self._distinct_id)
        return None

    def _capture_event(
        self,
        event: str,
        properties: Dict[str, Any],
        distinct_id: Optional[str] = None,
        groups: Optional[Dict[str, Any]] = None,
        personless: bool = False,
        options: Optional[Dict[str, Any]] = None,
    ) -> None:
        _capture_processor_event(
            self._client,
            event,
            properties,
            default_properties=self._properties,
            distinct_id=distinct_id,
            groups=groups if groups is not None else self._groups,
            personless=personless,
            options=options,
            default_options=self._options,
        )

    async def query(
        self,
        *,
        prompt: Any,
        options: Optional[ClaudeAgentOptions] = None,
        transport: Any = None,
        posthog_distinct_id: Optional[
            Union[str, Callable[["ResultMessage"], Optional[str]]]
        ] = None,
        posthog_trace_id: Optional[str] = None,
        posthog_properties: Optional[Dict[str, Any]] = None,
        posthog_privacy_mode: Optional[bool] = None,
        posthog_groups: Optional[Dict[str, Any]] = None,
        posthog_options: Optional[Dict[str, Any]] = None,
    ):
        """Drop-in replacement for claude_agent_sdk.query() with PostHog instrumentation.

        All original messages are yielded unchanged. PostHog events are emitted
        automatically in the background.

        Args:
            prompt: The prompt (same as claude_agent_sdk.query)
            options: ClaudeAgentOptions (same as claude_agent_sdk.query)
            transport: Optional transport (same as claude_agent_sdk.query)
            posthog_distinct_id: Override distinct_id for this query
            posthog_trace_id: Override trace_id for this query
            posthog_properties: Extra properties merged into all events for this query
            posthog_privacy_mode: Override privacy mode for this query
            posthog_groups: Override groups for this query
            posthog_options: Capture options for all events of this query, such
                as ``{"cookieless_mode": True}``. Named so it does not clash with
                ``options``, the Claude Agent SDK options.
        """
        from dataclasses import replace

        # Per-call overrides
        distinct_id_override = (
            posthog_distinct_id
            if (
                callable(posthog_distinct_id)
                or _user_distinct_id(posthog_distinct_id) is not None
            )
            else self._distinct_id
        )
        trace_id = posthog_trace_id or str(uuid.uuid4())
        extra_props = posthog_properties or {}
        extra_options = _ai_event_options(posthog_options)
        # Per-call privacy can enable redaction, but cannot disable the
        # processor-level setting. This preserves the existing precedence.
        privacy = self._privacy_mode or posthog_privacy_mode is True
        groups = posthog_groups or self._groups

        # Ensure partial messages are enabled for per-generation tracking
        if options is None:
            options = ClaudeAgentOptions(include_partial_messages=True)
        elif not options.include_partial_messages:
            options = replace(options, include_partial_messages=True)

        tracker = _GenerationTracker()
        query_start = time.time()
        generation_index = 0
        current_generation_span_id: Optional[str] = None

        # Track input/output for generation events
        initial_input: List[Dict[str, Any]] = []
        if isinstance(prompt, str):
            initial_input = [{"role": "user", "content": prompt}]
        if options and options.system_prompt and isinstance(options.system_prompt, str):
            initial_input = [
                {"role": "system", "content": options.system_prompt}
            ] + initial_input

        # Two-slot input tracking:
        # - current_input: input for the generation currently in progress
        # - next_input: tool results queued for the next generation
        #
        # The CLI sends each content block as its own AssistantMessage before
        # message_stop, and each tool result as its own UserMessage after it.
        # Queued input is promoted when the next generation starts, so it
        # does not matter which side of message_stop the tool results land on.
        # Input is used by one generation only: a generation with nothing
        # queued has no input.
        current_input: Optional[List[Dict[str, Any]]] = initial_input or None
        next_input: Optional[List[Dict[str, Any]]] = None

        # Accumulate assistant output per generation
        pending_output: List[Dict[str, Any]] = []

        # Tool spans waiting for their result, keyed by tool_use_id
        pending_tools: Dict[str, _PendingToolSpan] = {}

        try:
            async for message in original_query(
                prompt=prompt, options=options, transport=transport
            ):
                # All instrumentation is wrapped in try/except so PostHog errors
                # never interrupt the underlying Claude Agent SDK query.
                try:
                    if isinstance(message, StreamEvent):
                        if _starts_generation(message):
                            if tracker.current_span_id is not None:
                                # The previous request never finished (it was
                                # retried), so its partial output is dropped.
                                pending_output = []
                            current_input, next_input = _promote_input(
                                current_input, next_input
                            )
                        tracker.process_stream_event(message)

                        # Emit $ai_generation when a turn completes
                        if tracker.has_completed_generation():
                            gen = tracker.pop_generation()
                            generation_index += 1
                            current_generation_span_id = gen.span_id
                            self._emit_generation(
                                gen,
                                trace_id,
                                generation_index,
                                current_input,
                                pending_output or None,
                                distinct_id_override,
                                extra_props,
                                privacy,
                                groups,
                                extra_options=extra_options,
                            )
                            current_input = None
                            pending_output = []

                    elif isinstance(message, AssistantMessage):
                        tracker.set_model(message.model)
                        # Use the in-progress generation's span_id as parent for tool spans.
                        # AssistantMessage arrives before message_stop, so current_generation_span_id
                        # would be stale (from the previous turn). tracker.current_span_id gives us
                        # the correct in-progress generation.
                        parent_id = (
                            tracker.current_span_id or current_generation_span_id
                        )
                        for block in message.content:
                            if isinstance(block, ToolUseBlock):
                                self._start_tool_span(
                                    pending_tools,
                                    block,
                                    trace_id,
                                    parent_id,
                                    distinct_id_override,
                                    extra_props,
                                    privacy,
                                    groups,
                                    extra_options=extra_options,
                                )
                        if not _from_subagent(message):
                            # A subagent's own API calls are not this query's generations.
                            pending_output = _append_assistant_output(
                                pending_output, message.content
                            )

                    elif isinstance(message, UserMessage):
                        # Tool results close their tool spans, subagent ones included.
                        for block in _tool_result_blocks(message):
                            self._finish_tool_span(pending_tools, block, privacy)
                        if not _from_subagent(message):
                            # UserMessages carry tool results; queue them as input
                            # for the *next* generation.
                            if not tracker.had_any_stream_events:
                                # Without stream events, a tool result ends the
                                # assistant turn; the result fallback reports the
                                # final turn only.
                                pending_output = []
                            next_input = _format_user_input(
                                message.content, self._client, next_input
                            )

                    elif isinstance(message, ResultMessage):
                        self._flush_tool_spans(pending_tools)
                        # Fallback: if no StreamEvents were received, emit a single
                        # generation from ResultMessage aggregate data
                        if not tracker.had_any_stream_events:
                            self._emit_generation_from_result(
                                message,
                                trace_id,
                                tracker.last_model,
                                query_start,
                                initial_input,
                                pending_output,
                                distinct_id_override,
                                extra_props,
                                privacy,
                                groups,
                                extra_options=extra_options,
                            )

                        self._emit_trace(
                            message,
                            trace_id,
                            query_start,
                            distinct_id_override,
                            extra_props,
                            privacy,
                            groups,
                            extra_options=extra_options,
                        )

                except Exception as e:
                    log.debug(f"PostHog instrumentation error (non-fatal): {e}")

                yield message
        finally:
            # Tool spans still waiting for a result (the query ended
            # early, failed or was cancelled) are emitted without one.
            try:
                self._flush_tool_spans(pending_tools)
            except Exception as e:
                log.debug(f"PostHog instrumentation error (non-fatal): {e}")

    def _emit_generation(
        self,
        gen: _GenerationData,
        trace_id: str,
        generation_index: int,
        input_messages: Optional[List[Dict[str, Any]]],
        output_choices: Optional[List[Dict[str, Any]]],
        distinct_id: Any,
        extra_props: Dict[str, Any],
        privacy: bool,
        groups: Dict[str, Any],
        extra_options: Optional[Dict[str, Any]] = None,
    ) -> None:
        resolved_id = self._resolve_distinct_id(distinct_id)
        latency = (
            (gen.end_time - gen.start_time) if gen.start_time and gen.end_time else 0
        )

        properties: Dict[str, Any] = {
            "$ai_trace_id": trace_id,
            "$ai_span_id": gen.span_id,
            "$ai_span_name": f"generation_{generation_index}",
            "$ai_provider": "anthropic",
            "$ai_framework": "claude-agent-sdk",
            "$ai_model": gen.model,
            **(
                {"$ai_input_tokens": gen.input_tokens}
                if gen.input_tokens is not None
                else {}
            ),
            **(
                {"$ai_output_tokens": gen.output_tokens}
                if gen.output_tokens is not None
                else {}
            ),
            "$ai_latency": latency,
            **extra_props,
        }

        if input_messages is not None:
            properties["$ai_input"] = _with_privacy_mode(
                self._client,
                privacy,
                finalize_ai_content(input_messages, self._client),
            )
        if output_choices is not None:
            properties["$ai_output_choices"] = _with_privacy_mode(
                self._client,
                privacy,
                finalize_ai_content(output_choices, self._client),
            )

        if gen.cache_read_input_tokens:
            properties["$ai_cache_read_input_tokens"] = gen.cache_read_input_tokens
        if gen.cache_creation_input_tokens:
            properties["$ai_cache_creation_input_tokens"] = (
                gen.cache_creation_input_tokens
            )
        if gen.web_search_count:
            properties["$ai_web_search_count"] = gen.web_search_count
        if gen.raw_usage:
            properties["$ai_usage"] = gen.raw_usage

        if gen.stop_reason is not None:
            properties["$ai_stop_reason"] = gen.stop_reason

        self._capture_event(
            "$ai_generation",
            properties,
            resolved_id or trace_id,
            groups,
            personless=resolved_id is None,
            options=extra_options,
        )

    def _emit_generation_from_result(
        self,
        result: "ResultMessage",
        trace_id: str,
        model: Optional[str],
        query_start: float,
        input_messages: Optional[List[Dict[str, Any]]],
        output_choices: Optional[List[Dict[str, Any]]],
        distinct_id: Any,
        extra_props: Dict[str, Any],
        privacy: bool,
        groups: Dict[str, Any],
        extra_options: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Fallback: emit a single generation from ResultMessage aggregate data."""
        resolved_id = self._resolve_distinct_id(distinct_id)
        usage = result.usage or {}

        properties: Dict[str, Any] = {
            "$ai_trace_id": trace_id,
            "$ai_span_id": str(uuid.uuid4()),
            "$ai_span_name": "generation_1",
            "$ai_provider": "anthropic",
            "$ai_framework": "claude-agent-sdk",
            "$ai_model": model,
            **(
                {"$ai_input_tokens": usage["input_tokens"]}
                if usage.get("input_tokens") is not None
                else {}
            ),
            **(
                {"$ai_output_tokens": usage["output_tokens"]}
                if usage.get("output_tokens") is not None
                else {}
            ),
            "$ai_latency": result.duration_api_ms / 1000.0
            if result.duration_api_ms
            else 0,
            "$ai_is_error": result.is_error,
            **extra_props,
        }

        if input_messages is not None:
            properties["$ai_input"] = _with_privacy_mode(
                self._client,
                privacy,
                finalize_ai_content(input_messages, self._client),
            )
        if output_choices is not None:
            properties["$ai_output_choices"] = _with_privacy_mode(
                self._client,
                privacy,
                finalize_ai_content(output_choices, self._client),
            )

        cache_read = usage.get("cache_read_input_tokens")
        cache_creation = usage.get("cache_creation_input_tokens")
        if cache_read:
            properties["$ai_cache_read_input_tokens"] = cache_read
        if cache_creation:
            properties["$ai_cache_creation_input_tokens"] = cache_creation
        if usage:
            properties["$ai_usage"] = dict(usage)

        if result.total_cost_usd is not None:
            properties["$ai_total_cost_usd"] = result.total_cost_usd

        self._capture_event(
            "$ai_generation",
            properties,
            resolved_id or trace_id,
            groups,
            personless=resolved_id is None,
            options=extra_options,
        )

    def _start_tool_span(
        self,
        pending: Dict[str, _PendingToolSpan],
        block: "ToolUseBlock",
        trace_id: str,
        parent_span_id: Optional[str],
        distinct_id: Any,
        extra_props: Dict[str, Any],
        privacy: bool,
        groups: Dict[str, Any],
        extra_options: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Hold a tool span until its ToolResultBlock arrives.

        The span is emitted by ``_finish_tool_span`` with the result, error
        flag and latency, or by ``_flush_tool_spans`` without them if the
        result never arrives.
        """
        properties: Dict[str, Any] = {
            "$ai_trace_id": trace_id,
            "$ai_span_id": str(uuid.uuid4()),
            "$ai_parent_id": parent_span_id,
            "$ai_span_name": block.name,
            "$ai_span_type": "tool",
            "$ai_provider": "anthropic",
            "$ai_framework": "claude-agent-sdk",
            **extra_props,
        }

        span = _PendingToolSpan(
            properties=properties,
            start_time=time.time(),
            distinct_id=distinct_id,
            groups=groups,
            extra_options=extra_options,
            privacy=privacy,
            tool_input=_ensure_serializable(block.input),
        )
        tool_use_id = getattr(block, "id", None)
        if tool_use_id is None:
            # Nothing can match a result to this span, so emit it now.
            self._capture_tool_span(span)
            return
        # A repeated id would orphan the earlier span; emit it first.
        previous = pending.pop(tool_use_id, None)
        if previous is not None:
            self._capture_tool_span(previous)
        pending[tool_use_id] = span

    def _finish_tool_span(
        self,
        pending: Dict[str, _PendingToolSpan],
        block: Any,
        privacy: bool,
    ) -> None:
        """Emit the held tool span for a ToolResultBlock with its outcome."""
        tool_use_id = getattr(block, "tool_use_id", None)
        span = pending.pop(tool_use_id, None) if tool_use_id is not None else None
        if span is None:
            return
        span.properties["$ai_latency"] = time.time() - span.start_time
        span.result = block
        self._capture_tool_span(span)

    def _flush_tool_spans(self, pending: Dict[str, _PendingToolSpan]) -> None:
        """Emit tool spans whose result never arrived, without an outcome."""
        while pending:
            _, span = pending.popitem()
            self._capture_tool_span(span)

    def _capture_tool_span(self, span: _PendingToolSpan) -> None:
        """Send a tool span, building its content properties now."""
        properties = span.properties
        capture_content = (
            _with_privacy_mode(self._client, span.privacy, True) is not None
        )
        # Content passed in posthog_properties is replaced or, in privacy
        # mode, dropped.
        for key in ("$ai_input_state", "$ai_output_state", "$ai_error"):
            properties.pop(key, None)
        if capture_content:
            properties["$ai_input_state"] = finalize_ai_content(
                span.tool_input, self._client
            )
        result = span.result
        if result is not None:
            is_error = bool(getattr(result, "is_error", False))
            properties["$ai_is_error"] = is_error
            output = None
            if capture_content:
                output = finalize_ai_content(
                    format_tool_result_content(result, self._client), self._client
                )
                properties["$ai_output_state"] = output
            if is_error:
                # In privacy mode this is a fixed label, so output isn't needed.
                properties["$ai_error"] = _format_tool_error(
                    self._client, span.privacy, output
                )
        resolved_id = self._resolve_distinct_id(span.distinct_id)
        trace_id = properties["$ai_trace_id"]
        self._capture_event(
            "$ai_span",
            properties,
            resolved_id or trace_id,
            span.groups,
            personless=resolved_id is None,
            options=span.extra_options,
        )

    def _emit_trace(
        self,
        result: "ResultMessage",
        trace_id: str,
        query_start: float,
        distinct_id: Any,
        extra_props: Dict[str, Any],
        privacy: bool,
        groups: Dict[str, Any],
        extra_options: Optional[Dict[str, Any]] = None,
    ) -> None:
        resolved_id = self._resolve_distinct_id(distinct_id, result)
        latency = (
            result.duration_ms / 1000.0
            if result.duration_ms
            else (time.time() - query_start)
        )

        properties: Dict[str, Any] = {
            "$ai_trace_id": trace_id,
            "$ai_trace_name": "claude_agent_sdk_query",
            "$ai_provider": "anthropic",
            "$ai_framework": "claude-agent-sdk",
            "$ai_latency": latency,
            "$ai_is_error": result.is_error,
            **extra_props,
        }

        if result.total_cost_usd is not None:
            properties["$ai_total_cost_usd"] = result.total_cost_usd

        self._capture_event(
            "$ai_trace",
            properties,
            resolved_id or trace_id,
            groups,
            personless=resolved_id is None,
            options=extra_options,
        )

        # Flush to ensure events are sent before process exits
        try:
            if hasattr(self._client, "flush") and callable(self._client.flush):
                self._client.flush()
        except Exception as e:
            log.debug(f"Error flushing PostHog client: {e}")

    def _resolve_distinct_id(
        self,
        override: Any,
        result: Optional["ResultMessage"] = None,
    ) -> Optional[str]:
        """Resolve distinct_id from override, default, or active PostHog context."""
        if callable(override):
            if result:
                val = override(result)
                if _user_distinct_id(val) is not None:
                    return str(val)
            ctx_id = _resolve_distinct_id(None)
            return str(ctx_id) if ctx_id is not None else None
        elif _user_distinct_id(override) is not None:
            return str(override)
        # Fall back to instance default, then active PostHog context
        resolved = self._get_distinct_id(result)
        if resolved is not None:
            return resolved
        ctx_id = _resolve_distinct_id(None)
        return str(ctx_id) if ctx_id is not None else None


def _from_subagent(message: Any) -> bool:
    return getattr(message, "parent_tool_use_id", None) is not None


def _tool_result_blocks(message: "UserMessage") -> List[Any]:
    """The ToolResultBlocks in a UserMessage."""
    content = message.content
    if not isinstance(content, list):
        return []
    return [block for block in content if hasattr(block, "tool_use_id")]


def _starts_generation(message: "StreamEvent") -> bool:
    """Whether a main-agent API call is starting (subagent calls are skipped)."""
    return (
        not _from_subagent(message)
        and isinstance(message.event, dict)
        and message.event.get("type") == "message_start"
    )


def _promote_input(
    current_input: Optional[List[Dict[str, Any]]],
    next_input: Optional[List[Dict[str, Any]]],
) -> tuple[Optional[List[Dict[str, Any]]], None]:
    """Make queued input the input of the generation that is starting."""
    return (current_input if next_input is None else next_input), None
