import logging
import time
from datetime import datetime
from typing import Any, Callable, Dict, Optional, Union

from agents.tracing import Span, Trace
from agents.tracing.processor_interface import TracingProcessor
from agents.tracing.span_data import (
    AgentSpanData,
    CustomSpanData,
    FunctionSpanData,
    GenerationSpanData,
    GuardrailSpanData,
    HandoffSpanData,
    MCPListToolsSpanData,
    ResponseSpanData,
    SpeechGroupSpanData,
    SpeechSpanData,
    TranscriptionSpanData,
)

from posthog.ai.media import ensure_serializable as _ensure_serializable
from posthog.ai.sanitization import _full_ai_capture_enabled, _placeholder
from posthog.ai.utils import (
    _ai_event_options,
    _capture_processor_event,
    _format_error_summary,
    _privacy_mode_enabled,
    _resolve_ai_client,
    _resolve_distinct_id,
    _user_distinct_id,
    finalize_ai_content,
    with_privacy_mode as _with_privacy_mode,
)
from posthog.client import Client

log = logging.getLogger("posthog")

_AUDIO_MODEL_CONFIG_CONTENT_KEYS = frozenset({"prompt", "instructions"})


def _parse_iso_timestamp(iso_str: Optional[str]) -> Optional[float]:
    """Parse ISO timestamp to Unix timestamp."""
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return dt.timestamp()
    except (ValueError, AttributeError):
        return None


def _usage_count(usage: Any, key: str) -> Optional[int]:
    """Read a top-level token count from a usage dict or usage object."""
    if isinstance(usage, dict):
        return usage.get(key)
    return getattr(usage, key, None) if usage else None


def _usage_detail(usage: Any, details_keys: tuple, key: str) -> Optional[int]:
    """Read a token count nested under a usage details field.

    Agents span usage is a dict (generation spans) or an OpenAI usage object
    (response spans), with details under ``input_tokens_details``/
    ``output_tokens_details`` (Responses) or ``prompt_tokens_details``/
    ``completion_tokens_details`` (Chat Completions).
    """

    def get(container: Any, name: str) -> Any:
        if isinstance(container, dict):
            return container.get(name)
        return getattr(container, name, None)

    for details_key in details_keys:
        value = get(get(usage, details_key), key)
        if isinstance(value, int):
            return value
    return None


class PostHogTracingProcessor(TracingProcessor):
    """
    A tracing processor that sends OpenAI Agents SDK traces to PostHog.

    This processor implements the TracingProcessor interface from the OpenAI Agents SDK
    and maps agent traces, spans, and generations to PostHog's LLM analytics events.

    Example:
        ```python
        from agents import Agent, Runner
        from agents.tracing import add_trace_processor
        from posthog.ai.openai_agents import PostHogTracingProcessor

        # Create and register the processor
        processor = PostHogTracingProcessor(
            distinct_id="user@example.com",
            privacy_mode=False,
        )
        add_trace_processor(processor)

        # Run agents as normal - traces automatically sent to PostHog
        agent = Agent(name="Assistant", instructions="You are helpful.")
        result = Runner.run_sync(agent, "Hello!")
        ```
    """

    def __init__(
        self,
        client: Optional[Client] = None,
        distinct_id: Optional[Union[str, Callable[[Trace], Optional[str]]]] = None,
        privacy_mode: bool = False,
        groups: Optional[Dict[str, Any]] = None,
        properties: Optional[Dict[str, Any]] = None,
        options: Optional[Dict[str, Any]] = None,
    ):
        """
        Initialize the PostHog tracing processor.

        Args:
            client: Optional PostHog client instance. If not provided, uses the default client.
            distinct_id: Either a string distinct ID or a callable that takes a Trace
                and returns a distinct ID. When omitted or blank, falls back to the
                active PostHog context distinct ID (set via ``identify_context``),
                or uses the trace_id in personless mode.
            privacy_mode: If True, redacts input/output content from events.
            groups: Optional PostHog groups to associate with all events.
            properties: Optional additional properties to include with all events.
            options: Optional capture options for all events, such as
                ``{"cookieless_mode": True}``. They win over context options and
                ``super_options``. An event without a distinct ID always sends
                ``process_person_profile: False``.
        """
        self._client = _resolve_ai_client(client)
        self._distinct_id = distinct_id
        self._privacy_mode = privacy_mode
        self._groups = groups or {}
        self._properties = properties or {}
        self._options = _ai_event_options(options)

        # Track span start times for latency calculation
        self._span_start_times: Dict[str, float] = {}

        # Track trace metadata for associating with spans
        self._trace_metadata: Dict[str, Dict[str, Any]] = {}

        # Max entries to prevent unbounded growth if on_span_end/on_trace_end
        # is never called (e.g., due to an exception in the Agents SDK).
        self._max_tracked_entries = 10000

    def _get_distinct_id(self, trace: Optional[Trace]) -> Optional[str]:
        """Resolve the distinct ID for a trace.

        Returns the explicit distinct ID (string or callable result), the active
        PostHog context distinct ID, or None if neither is available. Callers
        should treat None as a signal to use a fallback ID in personless mode.
        """
        if callable(self._distinct_id):
            if trace:
                result = self._distinct_id(trace)
                if _user_distinct_id(result) is not None:
                    return str(result)
        elif _user_distinct_id(self._distinct_id) is not None:
            return str(self._distinct_id)
        ctx_id = _resolve_distinct_id(None)
        return str(ctx_id) if ctx_id is not None else None

    def _with_privacy_mode(self, value: Any) -> Any:
        """Apply privacy mode redaction if enabled."""
        return _with_privacy_mode(self._client, self._privacy_mode, value)

    def _privacy_enabled(self) -> bool:
        return _privacy_mode_enabled(self._client, self._privacy_mode)

    @staticmethod
    def _summarize_span_error(error_info: Any) -> str:
        # Agents SDK span errors are plain dicts, not exceptions: only a type name is structured.
        error_type = error_info.get("type") if isinstance(error_info, dict) else None
        return _format_error_summary(error_type)

    def _evict_stale_entries(self) -> None:
        """Evict oldest entries if dicts exceed max size to prevent unbounded growth."""
        if len(self._span_start_times) > self._max_tracked_entries:
            # Remove oldest entries by start time
            sorted_spans = sorted(self._span_start_times.items(), key=lambda x: x[1])
            for span_id, _ in sorted_spans[: len(sorted_spans) // 2]:
                del self._span_start_times[span_id]
            log.debug(
                "Evicted stale span start times (exceeded %d entries)",
                self._max_tracked_entries,
            )

        if len(self._trace_metadata) > self._max_tracked_entries:
            # Remove half the entries (oldest inserted via dict ordering in Python 3.7+)
            keys = list(self._trace_metadata.keys())
            for key in keys[: len(keys) // 2]:
                del self._trace_metadata[key]
            log.debug(
                "Evicted stale trace metadata (exceeded %d entries)",
                self._max_tracked_entries,
            )

    def _get_group_id(self, trace_id: str) -> Optional[str]:
        """Get the group_id for a trace from stored metadata."""
        if trace_id in self._trace_metadata:
            return self._trace_metadata[trace_id].get("group_id")
        return None

    def _capture_event(
        self,
        event: str,
        properties: Dict[str, Any],
        distinct_id: Optional[str] = None,
    ) -> None:
        """Capture an event without allowing telemetry failures to escape.

        Without a distinct ID, the event is personless and uses its trace ID.
        """
        resolved_id = _resolve_distinct_id(distinct_id)
        _capture_processor_event(
            self._client,
            event,
            properties,
            default_properties=self._properties,
            distinct_id=(
                resolved_id
                if resolved_id is not None
                else properties.get("$ai_trace_id")
            ),
            groups=self._groups,
            personless=resolved_id is None,
            default_options=self._options,
        )

    def on_trace_start(self, trace: Trace) -> None:
        """Called when a new trace begins. Stores metadata for spans; the $ai_trace event is emitted in on_trace_end."""
        try:
            self._evict_stale_entries()
            trace_id = trace.trace_id
            trace_name = trace.name
            group_id = getattr(trace, "group_id", None)
            metadata = getattr(trace, "metadata", None)

            distinct_id = self._get_distinct_id(trace)

            # Store trace metadata for later (used by spans and on_trace_end)
            self._trace_metadata[trace_id] = {
                "name": trace_name,
                "group_id": group_id,
                "metadata": metadata,
                "distinct_id": distinct_id,
                "start_time": time.time(),
            }
        except Exception as e:
            log.debug(f"Error in on_trace_start: {e}")

    def on_trace_end(self, trace: Trace) -> None:
        """Called when a trace completes. Emits the $ai_trace event with full metadata."""
        try:
            trace_id = trace.trace_id

            # Pop stored metadata (also cleans up)
            trace_info = self._trace_metadata.pop(trace_id, {})
            trace_name = trace_info.get("name") or trace.name
            group_id = trace_info.get("group_id") or getattr(trace, "group_id", None)
            metadata = trace_info.get("metadata") or getattr(trace, "metadata", None)
            distinct_id = (
                trace_info.get("distinct_id")
                if trace_info.get("distinct_id") is not None
                else self._get_distinct_id(trace)
            )

            # Calculate trace-level latency
            start_time = trace_info.get("start_time")
            latency = (time.time() - start_time) if start_time else None

            properties = {
                "$ai_trace_id": trace_id,
                "$ai_trace_name": trace_name,
                "$ai_provider": "openai",
                "$ai_framework": "openai-agents",
            }

            if latency is not None:
                properties["$ai_latency"] = latency

            # The Agents SDK group_id links traces from one conversation, which is
            # exactly what PostHog calls a session. $ai_group_id is still emitted
            # for anyone already querying it.
            if group_id:
                properties["$ai_session_id"] = group_id
                properties["$ai_group_id"] = group_id

            # Include trace metadata if present
            if metadata:
                properties["$ai_trace_metadata"] = self._with_privacy_mode(
                    _ensure_serializable(metadata)
                )

            self._capture_event(
                event="$ai_trace",
                distinct_id=distinct_id,
                properties=properties,
            )
        except Exception as e:
            log.debug(f"Error in on_trace_end: {e}")

    def on_span_start(self, span: Span[Any]) -> None:
        """Called when a new span begins."""
        try:
            self._evict_stale_entries()
            span_id = span.span_id
            self._span_start_times[span_id] = time.time()
        except Exception as e:
            log.debug(f"Error in on_span_start: {e}")

    def on_span_end(self, span: Span[Any]) -> None:
        """Called when a span completes."""
        try:
            span_id = span.span_id
            trace_id = span.trace_id
            parent_id = span.parent_id
            span_data = span.span_data

            # Calculate latency
            start_time = self._span_start_times.pop(span_id, None)
            if start_time:
                latency = time.time() - start_time
            else:
                # Fall back to parsing timestamps
                started = _parse_iso_timestamp(span.started_at)
                ended = _parse_iso_timestamp(span.ended_at)
                latency = (ended - started) if (started and ended) else 0

            # Get user-provided distinct ID from trace metadata (resolved at trace start).
            # None means no user-provided ID: _capture_event falls back to the
            # trace ID and makes the event personless.
            trace_info = self._trace_metadata.get(trace_id, {})
            distinct_id = (
                trace_info.get("distinct_id")
                if trace_info.get("distinct_id") is not None
                else self._get_distinct_id(None)
            )

            # Get group_id from trace metadata for linking
            group_id = self._get_group_id(trace_id)

            # Get error info if present
            error_info = span.error
            error_properties = {}
            if error_info:
                if isinstance(error_info, dict):
                    error_message = error_info.get("message", str(error_info))
                    error_type_raw = error_info.get("type", "")
                else:
                    error_message = str(error_info)
                    error_type_raw = ""

                # Categorize error type for cross-provider filtering/alerting
                error_type = "unknown"
                if (
                    "ModelBehaviorError" in error_type_raw
                    or "ModelBehaviorError" in error_message
                ):
                    error_type = "model_behavior_error"
                elif "UserError" in error_type_raw or "UserError" in error_message:
                    error_type = "user_error"
                elif (
                    "InputGuardrailTripwireTriggered" in error_type_raw
                    or "InputGuardrailTripwireTriggered" in error_message
                ):
                    error_type = "input_guardrail_triggered"
                elif (
                    "OutputGuardrailTripwireTriggered" in error_type_raw
                    or "OutputGuardrailTripwireTriggered" in error_message
                ):
                    error_type = "output_guardrail_triggered"
                elif (
                    "MaxTurnsExceeded" in error_type_raw
                    or "MaxTurnsExceeded" in error_message
                ):
                    error_type = "max_turns_exceeded"

                error_properties = {
                    "$ai_is_error": True,
                    "$ai_error": (
                        self._summarize_span_error(error_info)
                        if self._privacy_enabled()
                        else error_message
                    ),
                    "$ai_error_type": error_type,
                }

            # Dispatch based on span data type
            if isinstance(span_data, GenerationSpanData):
                self._handle_generation_span(
                    span_data,
                    trace_id,
                    span_id,
                    parent_id,
                    latency,
                    distinct_id,
                    group_id,
                    error_properties,
                )
            elif isinstance(span_data, FunctionSpanData):
                self._handle_function_span(
                    span_data,
                    trace_id,
                    span_id,
                    parent_id,
                    latency,
                    distinct_id,
                    group_id,
                    error_properties,
                )
            elif isinstance(span_data, AgentSpanData):
                self._handle_agent_span(
                    span_data,
                    trace_id,
                    span_id,
                    parent_id,
                    latency,
                    distinct_id,
                    group_id,
                    error_properties,
                )
            elif isinstance(span_data, HandoffSpanData):
                self._handle_handoff_span(
                    span_data,
                    trace_id,
                    span_id,
                    parent_id,
                    latency,
                    distinct_id,
                    group_id,
                    error_properties,
                )
            elif isinstance(span_data, GuardrailSpanData):
                self._handle_guardrail_span(
                    span_data,
                    trace_id,
                    span_id,
                    parent_id,
                    latency,
                    distinct_id,
                    group_id,
                    error_properties,
                )
            elif isinstance(span_data, ResponseSpanData):
                self._handle_response_span(
                    span_data,
                    trace_id,
                    span_id,
                    parent_id,
                    latency,
                    distinct_id,
                    group_id,
                    error_properties,
                )
            elif isinstance(span_data, CustomSpanData):
                self._handle_custom_span(
                    span_data,
                    trace_id,
                    span_id,
                    parent_id,
                    latency,
                    distinct_id,
                    group_id,
                    error_properties,
                )
            elif isinstance(
                span_data, (TranscriptionSpanData, SpeechSpanData, SpeechGroupSpanData)
            ):
                self._handle_audio_span(
                    span_data,
                    trace_id,
                    span_id,
                    parent_id,
                    latency,
                    distinct_id,
                    group_id,
                    error_properties,
                )
            elif isinstance(span_data, MCPListToolsSpanData):
                self._handle_mcp_span(
                    span_data,
                    trace_id,
                    span_id,
                    parent_id,
                    latency,
                    distinct_id,
                    group_id,
                    error_properties,
                )
            else:
                # Unknown span type - capture as generic span
                self._handle_generic_span(
                    span_data,
                    trace_id,
                    span_id,
                    parent_id,
                    latency,
                    distinct_id,
                    group_id,
                    error_properties,
                )

        except Exception as e:
            log.debug(f"Error in on_span_end: {e}")

    def _base_properties(
        self,
        trace_id: str,
        span_id: str,
        parent_id: Optional[str],
        latency: float,
        group_id: Optional[str],
        error_properties: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Build the base properties dict shared by all span handlers."""
        properties = {
            "$ai_trace_id": trace_id,
            "$ai_span_id": span_id,
            "$ai_parent_id": parent_id,
            "$ai_provider": "openai",
            "$ai_framework": "openai-agents",
            "$ai_latency": latency,
            **error_properties,
        }
        if group_id:
            properties["$ai_session_id"] = group_id
            properties["$ai_group_id"] = group_id
        return properties

    def _handle_generation_span(
        self,
        span_data: GenerationSpanData,
        trace_id: str,
        span_id: str,
        parent_id: Optional[str],
        latency: float,
        distinct_id: Optional[str],
        group_id: Optional[str],
        error_properties: Dict[str, Any],
    ) -> None:
        """Handle LLM generation spans - maps to $ai_generation event."""
        # Extract token usage
        usage = span_data.usage or {}
        # None when the span never reported a count: absent means unknown,
        # 0 is a report of nothing.
        input_tokens = usage.get("input_tokens")
        if input_tokens is None:
            input_tokens = usage.get("prompt_tokens")
        output_tokens = usage.get("output_tokens")
        if output_tokens is None:
            output_tokens = usage.get("completion_tokens")

        # Extract model config parameters
        model_config = span_data.model_config or {}
        model_params = {}
        for param in [
            "temperature",
            "max_tokens",
            "top_p",
            "frequency_penalty",
            "presence_penalty",
        ]:
            if param in model_config:
                model_params[param] = model_config[param]

        properties = {
            **self._base_properties(
                trace_id, span_id, parent_id, latency, group_id, error_properties
            ),
            "$ai_model": span_data.model,
            "$ai_model_parameters": model_params if model_params else None,
            "$ai_input": self._with_privacy_mode(
                finalize_ai_content(_ensure_serializable(span_data.input), self._client)
            ),
            "$ai_output_choices": self._with_privacy_mode(
                finalize_ai_content(
                    _ensure_serializable(span_data.output), self._client
                )
            ),
            **({"$ai_input_tokens": input_tokens} if input_tokens is not None else {}),
            **(
                {"$ai_output_tokens": output_tokens}
                if output_tokens is not None
                else {}
            ),
            # Sum of the reported sides; omitted when neither side was reported.
            **(
                {"$ai_total_tokens": (input_tokens or 0) + (output_tokens or 0)}
                if input_tokens is not None or output_tokens is not None
                else {}
            ),
        }

        # Add optional token fields if present. The Agents SDK nests cached
        # tokens under the usage details fields; flat keys are kept for custom
        # models. Nested reasoning is not forwarded: compatible providers count
        # it inside the output total, and the cost backend would add it again.
        if usage.get("reasoning_tokens"):
            properties["$ai_reasoning_tokens"] = usage["reasoning_tokens"]
        cache_read_tokens = usage.get("cache_read_input_tokens")
        if not cache_read_tokens:
            cache_read_tokens = _usage_detail(
                usage,
                ("input_tokens_details", "prompt_tokens_details"),
                "cached_tokens",
            )
            if cache_read_tokens:
                # OpenAI-shaped usage counts cached tokens inside input_tokens.
                # Say so explicitly: the cost backend otherwise infers exclusive
                # reporting from Claude model names served through compatible
                # endpoints. A caller-supplied value still takes precedence.
                properties["$ai_cache_reporting_exclusive"] = False
        if cache_read_tokens:
            properties["$ai_cache_read_input_tokens"] = cache_read_tokens
        cache_write_tokens = usage.get("cache_creation_input_tokens")
        if not cache_write_tokens:
            cache_write_tokens = _usage_detail(
                usage,
                ("input_tokens_details", "prompt_tokens_details"),
                "cache_write_tokens",
            )
            if cache_write_tokens:
                # input_tokens include cache writes too, with or without reads.
                properties["$ai_cache_reporting_exclusive"] = False
        if cache_write_tokens:
            properties["$ai_cache_creation_input_tokens"] = cache_write_tokens

        # Extract stop reason from response if available
        response = getattr(span_data, "response", None)
        if response is not None:
            finish_reason = getattr(response, "finish_reason", None)
            if finish_reason is not None:
                properties["$ai_stop_reason"] = finish_reason

        self._capture_event("$ai_generation", properties, distinct_id)

    def _handle_function_span(
        self,
        span_data: FunctionSpanData,
        trace_id: str,
        span_id: str,
        parent_id: Optional[str],
        latency: float,
        distinct_id: Optional[str],
        group_id: Optional[str],
        error_properties: Dict[str, Any],
    ) -> None:
        """Handle function/tool call spans - maps to $ai_span event."""
        properties = {
            **self._base_properties(
                trace_id, span_id, parent_id, latency, group_id, error_properties
            ),
            "$ai_span_name": span_data.name,
            "$ai_span_type": "tool",
            "$ai_input_state": self._with_privacy_mode(
                finalize_ai_content(_ensure_serializable(span_data.input), self._client)
            ),
            "$ai_output_state": self._with_privacy_mode(
                finalize_ai_content(
                    _ensure_serializable(span_data.output), self._client
                )
            ),
        }

        if span_data.mcp_data:
            properties["$ai_mcp_data"] = _ensure_serializable(span_data.mcp_data)

        self._capture_event("$ai_span", properties, distinct_id)

    def _handle_agent_span(
        self,
        span_data: AgentSpanData,
        trace_id: str,
        span_id: str,
        parent_id: Optional[str],
        latency: float,
        distinct_id: Optional[str],
        group_id: Optional[str],
        error_properties: Dict[str, Any],
    ) -> None:
        """Handle agent execution spans - maps to $ai_span event."""
        properties = {
            **self._base_properties(
                trace_id, span_id, parent_id, latency, group_id, error_properties
            ),
            "$ai_span_name": span_data.name,
            "$ai_span_type": "agent",
        }

        if span_data.handoffs:
            properties["$ai_agent_handoffs"] = span_data.handoffs
        if span_data.tools:
            properties["$ai_agent_tools"] = span_data.tools
        if span_data.output_type:
            properties["$ai_agent_output_type"] = span_data.output_type

        self._capture_event("$ai_span", properties, distinct_id)

    def _handle_handoff_span(
        self,
        span_data: HandoffSpanData,
        trace_id: str,
        span_id: str,
        parent_id: Optional[str],
        latency: float,
        distinct_id: Optional[str],
        group_id: Optional[str],
        error_properties: Dict[str, Any],
    ) -> None:
        """Handle agent handoff spans - maps to $ai_span event."""
        properties = {
            **self._base_properties(
                trace_id, span_id, parent_id, latency, group_id, error_properties
            ),
            "$ai_span_name": f"{span_data.from_agent} -> {span_data.to_agent}",
            "$ai_span_type": "handoff",
            "$ai_handoff_from_agent": span_data.from_agent,
            "$ai_handoff_to_agent": span_data.to_agent,
        }

        self._capture_event("$ai_span", properties, distinct_id)

    def _handle_guardrail_span(
        self,
        span_data: GuardrailSpanData,
        trace_id: str,
        span_id: str,
        parent_id: Optional[str],
        latency: float,
        distinct_id: Optional[str],
        group_id: Optional[str],
        error_properties: Dict[str, Any],
    ) -> None:
        """Handle guardrail execution spans - maps to $ai_span event."""
        properties = {
            **self._base_properties(
                trace_id, span_id, parent_id, latency, group_id, error_properties
            ),
            "$ai_span_name": span_data.name,
            "$ai_span_type": "guardrail",
            "$ai_guardrail_triggered": span_data.triggered,
        }

        self._capture_event("$ai_span", properties, distinct_id)

    def _handle_response_span(
        self,
        span_data: ResponseSpanData,
        trace_id: str,
        span_id: str,
        parent_id: Optional[str],
        latency: float,
        distinct_id: Optional[str],
        group_id: Optional[str],
        error_properties: Dict[str, Any],
    ) -> None:
        """Handle OpenAI Response API spans - maps to $ai_generation event."""
        response = span_data.response
        response_id = response.id if response else None

        # Try to extract usage from response. With trace_include_sensitive_data
        # off the SDK leaves the response unset but still records usage on the
        # span, as a dict of the same shape.
        usage = getattr(response, "usage", None) if response else None
        if usage is None:
            usage = getattr(span_data, "usage", None)
        total_cost_usd = getattr(usage, "cost", None) if usage else None
        # None when the response never reported a count: absent means unknown,
        # 0 is a report of nothing.
        input_tokens = _usage_count(usage, "input_tokens")
        output_tokens = _usage_count(usage, "output_tokens")

        # Try to extract model from response
        model = getattr(response, "model", None) if response else None

        properties = {
            **self._base_properties(
                trace_id, span_id, parent_id, latency, group_id, error_properties
            ),
            "$ai_model": model,
            "$ai_response_id": response_id,
            "$ai_input": self._with_privacy_mode(
                finalize_ai_content(_ensure_serializable(span_data.input), self._client)
            ),
            **({"$ai_input_tokens": input_tokens} if input_tokens is not None else {}),
            **(
                {"$ai_output_tokens": output_tokens}
                if output_tokens is not None
                else {}
            ),
            # Sum of the reported sides; omitted when neither side was reported.
            **(
                {"$ai_total_tokens": (input_tokens or 0) + (output_tokens or 0)}
                if input_tokens is not None or output_tokens is not None
                else {}
            ),
        }

        if total_cost_usd is not None:
            properties["$ai_total_cost_usd"] = total_cost_usd

        if usage:
            cache_read_tokens = _usage_detail(
                usage, ("input_tokens_details",), "cached_tokens"
            )
            cache_write_tokens = _usage_detail(
                usage, ("input_tokens_details",), "cache_write_tokens"
            )
            if cache_read_tokens:
                properties["$ai_cache_read_input_tokens"] = cache_read_tokens
            if cache_write_tokens:
                properties["$ai_cache_creation_input_tokens"] = cache_write_tokens
            if cache_read_tokens or cache_write_tokens:
                # Responses input_tokens include cache reads and writes.
                properties["$ai_cache_reporting_exclusive"] = False

        # Extract output content from response
        if response:
            output_items = getattr(response, "output", None)
            if output_items:
                properties["$ai_output_choices"] = self._with_privacy_mode(
                    finalize_ai_content(
                        _ensure_serializable(output_items), self._client
                    )
                )

            # Extract stop reason (status) from response
            status = getattr(response, "status", None)
            if status is not None:
                properties["$ai_stop_reason"] = status

        self._capture_event("$ai_generation", properties, distinct_id)

    def _handle_custom_span(
        self,
        span_data: CustomSpanData,
        trace_id: str,
        span_id: str,
        parent_id: Optional[str],
        latency: float,
        distinct_id: Optional[str],
        group_id: Optional[str],
        error_properties: Dict[str, Any],
    ) -> None:
        """Handle custom user-defined spans - maps to $ai_span event."""
        properties = {
            **self._base_properties(
                trace_id, span_id, parent_id, latency, group_id, error_properties
            ),
            "$ai_span_name": span_data.name,
            "$ai_span_type": "custom",
            "$ai_custom_data": self._with_privacy_mode(
                _ensure_serializable(span_data.data)
            ),
        }

        self._capture_event("$ai_span", properties, distinct_id)

    def _handle_audio_span(
        self,
        span_data: Union[TranscriptionSpanData, SpeechSpanData, SpeechGroupSpanData],
        trace_id: str,
        span_id: str,
        parent_id: Optional[str],
        latency: float,
        distinct_id: Optional[str],
        group_id: Optional[str],
        error_properties: Dict[str, Any],
    ) -> None:
        """Handle audio-related spans (transcription, speech) - maps to $ai_span event."""
        span_type = span_data.type  # "transcription", "speech", or "speech_group"

        properties = {
            **self._base_properties(
                trace_id, span_id, parent_id, latency, group_id, error_properties
            ),
            "$ai_span_name": span_type,
            "$ai_span_type": span_type,
        }

        # Add model info if available
        if hasattr(span_data, "model") and span_data.model:
            properties["$ai_model"] = span_data.model

        # Add model config if available (pass-through property)
        if hasattr(span_data, "model_config") and span_data.model_config:
            properties["model_config"] = self._redact_audio_model_config(
                _ensure_serializable(span_data.model_config)
            )

        # Add time to first audio byte for speech spans (pass-through property)
        if hasattr(span_data, "first_content_at") and span_data.first_content_at:
            properties["first_content_at"] = span_data.first_content_at

        # Add audio format info (pass-through properties)
        if hasattr(span_data, "input_format"):
            properties["audio_input_format"] = span_data.input_format
        if hasattr(span_data, "output_format"):
            properties["audio_output_format"] = span_data.output_format

        # Capture the input. For speech (TTS) spans the input is the text to
        # synthesize. For transcription spans the input is the base64-encoded
        # audio — a bare string with no key/parent context the structural
        # redactor can't recognize, so redact it here (or pass it through in
        # multimodal mode) rather than leaking raw base64 into $ai_input.
        if (
            hasattr(span_data, "input")
            and span_data.input
            and isinstance(span_data.input, str)
        ):
            if span_type == "transcription":
                audio_input: Any = (
                    span_data.input
                    if _full_ai_capture_enabled(self._client)
                    else _placeholder(
                        getattr(span_data, "input_format", None) or "audio"
                    )
                )
                properties["$ai_input"] = self._with_privacy_mode(audio_input)
            else:
                properties["$ai_input"] = self._with_privacy_mode(
                    finalize_ai_content(
                        _ensure_serializable(span_data.input), self._client
                    )
                )

        if hasattr(span_data, "output") and isinstance(span_data.output, str):
            properties["$ai_output_state"] = self._with_privacy_mode(
                finalize_ai_content(
                    _ensure_serializable(span_data.output), self._client
                )
            )

        self._capture_event("$ai_span", properties, distinct_id)

    def _redact_audio_model_config(self, model_config: Any) -> Any:
        # The STT prompt and TTS instructions are user-authored text.
        if not isinstance(model_config, dict) or not self._privacy_enabled():
            return model_config
        return {
            key: (None if key in _AUDIO_MODEL_CONFIG_CONTENT_KEYS else value)
            for key, value in model_config.items()
        }

    def _handle_mcp_span(
        self,
        span_data: MCPListToolsSpanData,
        trace_id: str,
        span_id: str,
        parent_id: Optional[str],
        latency: float,
        distinct_id: Optional[str],
        group_id: Optional[str],
        error_properties: Dict[str, Any],
    ) -> None:
        """Handle MCP (Model Context Protocol) spans - maps to $ai_span event."""
        properties = {
            **self._base_properties(
                trace_id, span_id, parent_id, latency, group_id, error_properties
            ),
            "$ai_span_name": f"mcp:{span_data.server}",
            "$ai_span_type": "mcp_tools",
            "$ai_mcp_server": span_data.server,
            "$ai_mcp_tools": span_data.result,
        }

        self._capture_event("$ai_span", properties, distinct_id)

    def _handle_generic_span(
        self,
        span_data: Any,
        trace_id: str,
        span_id: str,
        parent_id: Optional[str],
        latency: float,
        distinct_id: Optional[str],
        group_id: Optional[str],
        error_properties: Dict[str, Any],
    ) -> None:
        """Handle unknown span types - maps to $ai_span event."""
        span_type = getattr(span_data, "type", "unknown")

        properties = {
            **self._base_properties(
                trace_id, span_id, parent_id, latency, group_id, error_properties
            ),
            "$ai_span_name": span_type,
            "$ai_span_type": span_type,
        }

        # Try to export span data
        if hasattr(span_data, "export"):
            try:
                exported = span_data.export()
                properties["$ai_span_data"] = _ensure_serializable(exported)
            except Exception:
                pass

        self._capture_event("$ai_span", properties, distinct_id)

    def shutdown(self) -> None:
        """Clean up resources when the application stops."""
        try:
            self._span_start_times.clear()
            self._trace_metadata.clear()

            # Flush the PostHog client if possible
            if hasattr(self._client, "flush") and callable(self._client.flush):
                self._client.flush()
        except Exception as e:
            log.debug(f"Error in shutdown: {e}")

    def force_flush(self) -> None:
        """Force immediate processing of any queued events."""
        try:
            if hasattr(self._client, "flush") and callable(self._client.flush):
                self._client.flush()
        except Exception as e:
            log.debug(f"Error in force_flush: {e}")
