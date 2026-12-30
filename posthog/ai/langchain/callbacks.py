try:
    import langchain_core  # noqa: F401
except ImportError:
    raise ModuleNotFoundError(
        "Please install LangChain to use this feature: 'pip install langchain-core'"
    )

import json
import logging
import sys
import time
from dataclasses import dataclass, field
from typing import (
    Any,
    Dict,
    List,
    Optional,
    Sequence,
    Union,
    cast,
)
from uuid import UUID

try:
    # LangChain 1.0+ and modern 0.x with langchain-core
    from langchain_core.agents import AgentAction, AgentFinish
    from langchain_core.callbacks.base import BaseCallbackHandler
except (ImportError, ModuleNotFoundError):
    # Fallback for older LangChain versions
    from langchain.callbacks.base import BaseCallbackHandler
    from langchain.schema.agent import AgentAction, AgentFinish
from langchain_core.documents import Document
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    FunctionMessage,
    HumanMessage,
    SystemMessage,
    ToolCall,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, LLMResult
from pydantic import BaseModel

from posthog.ai.gateway import warn_if_posthog_ai_gateway
from posthog.ai.utils import (
    _format_tool_error,
    _ai_event_options,
    _capture_ai_event,
    _extract_cache_creation_ttl_breakdown,
    _resolve_ai_client,
    _resolve_distinct_id,
    finalize_ai_content,
    _format_ai_error,
    get_model_params,
    _privacy_mode_enabled,
    _redact_mcp_tool_credentials,
    _responses_stop_reason,
    _stream_error_event_status,
    with_privacy_mode,
)
from posthog.client import Client

log = logging.getLogger("posthog")


@dataclass
class SpanMetadata:
    name: str
    """Name of the run: chain name, model name, etc."""
    start_time: float
    """Start time of the run."""
    end_time: Optional[float]
    """End time of the run."""
    input: Optional[Any]
    """Input of the run: messages, prompt variables, etc."""
    span_type: Optional[str] = field(default=None, kw_only=True)
    """`$ai_span_type` of the run, e.g. "tool" for tool runs."""

    @property
    def latency(self) -> float:
        if not self.end_time:
            return 0
        return self.end_time - self.start_time


@dataclass
class GenerationMetadata(SpanMetadata):
    provider: Optional[str] = None
    """Provider of the run: OpenAI, Anthropic"""
    model: Optional[str] = None
    """Model used in the run"""
    model_params: Optional[Dict[str, Any]] = None
    """Model parameters of the run: temperature, max_tokens, etc."""
    base_url: Optional[str] = None
    """Base URL of the provider's API used in the run."""
    tools: Optional[List[Dict[str, Any]]] = None
    """Tools provided to the model."""
    posthog_properties: Optional[Dict[str, Any]] = None
    """PostHog properties of the run."""
    posthog_options: Optional[Dict[str, Any]] = None
    """PostHog capture options of the run."""


RunMetadata = Union[SpanMetadata, GenerationMetadata]
RunMetadataStorage = Dict[UUID, RunMetadata]


class CallbackHandler(BaseCallbackHandler):
    """
    The PostHog LLM observability callback handler for LangChain.
    """

    _ph_client: Client
    """PostHog client instance."""

    _distinct_id: Optional[Union[str, int, UUID]]
    """Distinct ID of the user to associate the trace with."""

    _trace_id: Optional[Union[str, int, float, UUID]]
    """Global trace ID to be sent with every event. Otherwise, the top-level run ID is used."""

    _trace_input: Optional[Any]
    """The input at the start of the trace. Any JSON object."""

    _trace_name: Optional[str]
    """Name of the trace, exposed in the UI."""

    _properties: Optional[Dict[str, Any]]
    """Global properties to be sent with every event."""

    _options: Dict[str, Any]
    """Global capture options to be sent with every event."""

    _runs: RunMetadataStorage
    """Mapping of run IDs to run metadata as run metadata is only available on the start of generation."""

    _parent_tree: Dict[UUID, UUID]
    """
    A dictionary that maps chain run IDs to their parent chain run IDs (parent pointer tree),
    so the top level can be found from a bottom-level run ID.
    """

    def __init__(
        self,
        client: Optional[Client] = None,
        *,
        distinct_id: Optional[Union[str, int, UUID]] = None,
        trace_id: Optional[Union[str, int, float, UUID]] = None,
        properties: Optional[Dict[str, Any]] = None,
        privacy_mode: bool = False,
        groups: Optional[Dict[str, Any]] = None,
        options: Optional[Dict[str, Any]] = None,
    ):
        """
        Args:
            client: PostHog client instance.
            distinct_id: Optional distinct ID of the user to associate the trace with.
                When omitted or blank, falls back to the active PostHog context
                distinct ID (set via ``identify_context``), or sends personless
                events if neither is set.
            trace_id: Optional trace ID to use for the event.
            properties: Optional additional metadata to use for the trace.
            privacy_mode: Whether to redact the input and output of the trace.
            groups: Optional additional PostHog groups to use for the trace.
            options: Optional capture options for every event of the trace, such
                as ``{"cookieless_mode": True}``. They win over a run's
                ``posthog_options`` metadata, context options and
                ``super_options``. An event without a distinct ID always sends
                ``process_person_profile: False``.
        """
        self._ph_client = _resolve_ai_client(client)
        self._distinct_id = distinct_id
        self._trace_id = trace_id
        self._properties = properties or {}
        self._privacy_mode = privacy_mode
        self._groups = groups or {}
        self._options = _ai_event_options(options)
        self._runs = {}
        self._parent_tree = {}

    def on_chain_start(
        self,
        serialized: Dict[str, Any],
        inputs: Dict[str, Any],
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs,
    ):
        """Record the start of a LangChain chain run for trace/span tracking."""
        self._log_debug_event("on_chain_start", run_id, parent_run_id, inputs=inputs)
        self._set_parent_of_run(run_id, parent_run_id)
        self._set_trace_or_span_metadata(
            serialized, inputs, run_id, parent_run_id, **kwargs
        )

    def on_chain_end(
        self,
        outputs: Dict[str, Any],
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        **kwargs: Any,
    ):
        """Capture a completed LangChain chain run as a trace or span."""
        self._capture_trace_or_span_run(
            "on_chain_end", "outputs", outputs, run_id, parent_run_id
        )

    def on_chain_error(
        self,
        error: BaseException,
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        **kwargs: Any,
    ):
        """Capture a failed LangChain chain run as a trace or span."""
        self._capture_trace_or_span_run(
            "on_chain_error", "error", error, run_id, parent_run_id
        )

    def on_chat_model_start(
        self,
        serialized: Dict[str, Any],
        messages: List[List[BaseMessage]],
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        **kwargs,
    ):
        """Record the start of a chat model run for generation tracking."""
        self._log_debug_event(
            "on_chat_model_start", run_id, parent_run_id, messages=messages
        )
        self._set_parent_of_run(run_id, parent_run_id)
        input = [
            _convert_message_to_dict(message) for row in messages for message in row
        ]
        self._set_llm_metadata(serialized, run_id, input, **kwargs)

    def on_llm_start(
        self,
        serialized: Dict[str, Any],
        prompts: List[str],
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        **kwargs: Any,
    ):
        """Record the start of an LLM run for generation tracking."""
        self._log_debug_event("on_llm_start", run_id, parent_run_id, prompts=prompts)
        self._set_parent_of_run(run_id, parent_run_id)
        self._set_llm_metadata(serialized, run_id, prompts, **kwargs)

    def on_llm_new_token(
        self,
        token: str,
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        **kwargs: Any,
    ) -> Any:
        """Run on new LLM token. Only available when streaming is enabled."""
        self._log_debug_event("on_llm_new_token", run_id, parent_run_id, token=token)

    def on_llm_end(
        self,
        response: LLMResult,
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        **kwargs: Any,
    ):
        """
        The callback works for both streaming and non-streaming runs. For streaming runs, the chain must set `stream_usage=True` in the LLM.
        """
        self._capture_generation_run(
            "on_llm_end", "response", response, run_id, parent_run_id, kwargs=kwargs
        )

    def on_llm_error(
        self,
        error: BaseException,
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        **kwargs: Any,
    ):
        """Capture a failed LLM run as a PostHog AI generation event."""
        self._capture_generation_run(
            "on_llm_error", "error", error, run_id, parent_run_id
        )

    def on_tool_start(
        self,
        serialized: Optional[Dict[str, Any]],
        input_str: str,
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Any:
        """Record the start of a LangChain tool run for span tracking."""
        self._log_debug_event(
            "on_tool_start", run_id, parent_run_id, input_str=input_str
        )
        self._set_parent_of_run(run_id, parent_run_id)
        self._set_trace_or_span_metadata(
            serialized, input_str, run_id, parent_run_id, span_type="tool", **kwargs
        )

    def on_tool_end(
        self,
        output: str,
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        **kwargs: Any,
    ) -> Any:
        """Capture a completed LangChain tool run as a span."""
        self._capture_trace_or_span_run(
            "on_tool_end", "output", output, run_id, parent_run_id
        )

    def on_tool_error(
        self,
        error: BaseException,
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        tags: Optional[list[str]] = None,
        **kwargs: Any,
    ) -> Any:
        """Capture a failed LangChain tool run as a span."""
        self._capture_trace_or_span_run(
            "on_tool_error", "error", error, run_id, parent_run_id
        )

    def on_retriever_start(
        self,
        serialized: Optional[Dict[str, Any]],
        query: str,
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Any:
        """Record the start of a LangChain retriever run for span tracking."""
        self._log_debug_event("on_retriever_start", run_id, parent_run_id, query=query)
        self._set_parent_of_run(run_id, parent_run_id)
        self._set_trace_or_span_metadata(
            serialized, query, run_id, parent_run_id, **kwargs
        )

    def on_retriever_end(
        self,
        documents: Sequence[Document],
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        **kwargs: Any,
    ):
        """Capture a completed LangChain retriever run as a span."""
        self._capture_trace_or_span_run(
            "on_retriever_end", "documents", documents, run_id, parent_run_id
        )

    def on_retriever_error(
        self,
        error: BaseException,
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        tags: Optional[list[str]] = None,
        **kwargs: Any,
    ) -> Any:
        """Run when Retriever errors."""
        self._capture_trace_or_span_run(
            "on_retriever_error", "error", error, run_id, parent_run_id
        )

    def on_agent_action(
        self,
        action: AgentAction,
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        **kwargs: Any,
    ) -> Any:
        """Run on agent action."""
        self._log_debug_event("on_agent_action", run_id, parent_run_id, action=action)
        self._set_parent_of_run(run_id, parent_run_id)
        self._set_trace_or_span_metadata(None, action, run_id, parent_run_id, **kwargs)

    def on_agent_finish(
        self,
        finish: AgentFinish,
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        **kwargs: Any,
    ) -> Any:
        """Capture a completed LangChain agent action as a span."""
        self._capture_trace_or_span_run(
            "on_agent_finish", "finish", finish, run_id, parent_run_id
        )

    def _capture_trace_or_span_run(
        self,
        event_name: str,
        payload_name: str,
        payload: Any,
        run_id: UUID,
        parent_run_id: Optional[UUID],
    ):
        self._log_debug_event(
            event_name, run_id, parent_run_id, **{payload_name: payload}
        )
        self._pop_run_and_capture_trace_or_span(run_id, parent_run_id, payload)

    def _capture_generation_run(
        self,
        event_name: str,
        payload_name: str,
        payload: Any,
        run_id: UUID,
        parent_run_id: Optional[UUID],
        **extra: Any,
    ):
        self._log_debug_event(
            event_name, run_id, parent_run_id, **{payload_name: payload}, **extra
        )
        self._pop_run_and_capture_generation(run_id, parent_run_id, payload)

    def _set_parent_of_run(self, run_id: UUID, parent_run_id: Optional[UUID] = None):
        """
        Set the parent run ID for a chain run. If there is no parent, the run is the root.
        """
        if parent_run_id is not None:
            self._parent_tree[run_id] = parent_run_id

    def _pop_parent_of_run(self, run_id: UUID):
        """
        Remove the parent run ID for a chain run.
        """
        try:
            self._parent_tree.pop(run_id)
        except KeyError:
            pass

    def _find_root_run(self, run_id: UUID) -> UUID:
        """
        Finds the root ID of a chain run.
        """
        id: UUID = run_id
        while id in self._parent_tree:
            id = self._parent_tree[id]
        return id

    def _set_trace_or_span_metadata(
        self,
        serialized: Optional[Dict[str, Any]],
        input: Any,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        span_type: Optional[str] = None,
        **kwargs,
    ):
        default_name = "trace" if parent_run_id is None else "span"
        run_name = _get_langchain_run_name(serialized, **kwargs) or default_name
        self._runs[run_id] = SpanMetadata(
            name=run_name,
            input=input,
            start_time=time.time(),
            end_time=None,
            span_type=span_type,
        )

    def _set_llm_metadata(
        self,
        serialized: Dict[str, Any],
        run_id: UUID,
        messages: Union[List[Dict[str, Any]], List[str]],
        metadata: Optional[Dict[str, Any]] = None,
        invocation_params: Optional[Dict[str, Any]] = None,
        **kwargs,
    ):
        run_name = _get_langchain_run_name(serialized, **kwargs) or "generation"
        generation = GenerationMetadata(
            name=run_name, input=messages, start_time=time.time(), end_time=None
        )
        if isinstance(invocation_params, dict):
            generation.model_params = get_model_params(invocation_params)
            if tools := invocation_params.get("tools"):
                generation.tools = tools
        if isinstance(metadata, dict):
            if model := metadata.get("ls_model_name"):
                generation.model = model
            if provider := metadata.get("ls_provider"):
                generation.provider = provider

            generation.posthog_properties = metadata.get("posthog_properties")
            generation.posthog_options = metadata.get("posthog_options")
        try:
            base_url = serialized["kwargs"]["openai_api_base"]
            if base_url is not None:
                generation.base_url = base_url
        except KeyError:
            pass
        self._runs[run_id] = generation

    def _pop_run_metadata(self, run_id: UUID) -> Optional[RunMetadata]:
        end_time = time.time()
        try:
            run = self._runs.pop(run_id)
        except KeyError:
            log.warning(f"No run metadata found for run {run_id}")
            return None
        run.end_time = end_time
        return run

    def _get_trace_id(self, run_id: UUID):
        trace_id = self._trace_id or self._find_root_run(run_id)
        if not trace_id:
            return run_id
        return trace_id

    def _get_parent_run_id(
        self, trace_id: Any, run_id: UUID, parent_run_id: Optional[UUID]
    ):
        """
        Replace the parent run ID with the trace ID for second level runs when a custom trace ID is set.
        """
        if parent_run_id is not None and parent_run_id not in self._parent_tree:
            return trace_id
        return parent_run_id

    def _pop_run_and_capture_trace_or_span(
        self, run_id: UUID, parent_run_id: Optional[UUID], outputs: Any
    ):
        trace_id = self._get_trace_id(run_id)
        self._pop_parent_of_run(run_id)
        run = self._pop_run_metadata(run_id)
        if not run:
            return
        if isinstance(run, GenerationMetadata):
            log.warning(
                f"Run {run_id} is a generation, but attempted to be captured as a trace or span."
            )
            return
        self._capture_trace_or_span(
            trace_id,
            run_id,
            run,
            outputs,
            self._get_parent_run_id(trace_id, run_id, parent_run_id),
        )

    def _capture_trace_or_span(
        self,
        trace_id: Any,
        run_id: UUID,
        run: SpanMetadata,
        outputs: Any,
        parent_run_id: Optional[UUID],
        event_name_override: Optional[str] = None,
    ):
        event_name = event_name_override or (
            "$ai_trace" if parent_run_id is None else "$ai_span"
        )
        event_properties = {
            "$ai_trace_id": trace_id,
            "$ai_input_state": with_privacy_mode(
                self._ph_client,
                self._privacy_mode,
                finalize_ai_content(run.input, self._ph_client),
            ),
            "$ai_latency": run.latency,
            "$ai_span_name": run.name,
            "$ai_span_id": run_id,
            "$ai_framework": "langchain",
        }
        if parent_run_id is not None:
            event_properties["$ai_parent_id"] = parent_run_id
        if run.span_type is not None and event_name == "$ai_span":
            event_properties["$ai_span_type"] = run.span_type
        if self._properties:
            event_properties.update(self._properties)

        if _is_langgraph_control_flow(outputs, is_root=parent_run_id is None):
            # An interrupt or handoff, not a failure. An interrupt reports what it
            # is waiting on under the key `invoke` returns it in.
            if interrupts := _pending_interrupts(outputs):
                event_properties["$ai_output_state"] = with_privacy_mode(
                    self._ph_client,
                    self._privacy_mode,
                    finalize_ai_content({"__interrupt__": interrupts}, self._ph_client),
                )

        elif isinstance(outputs, BaseException):
            event_properties["$ai_error"] = _format_ai_error(
                self._ph_client, self._privacy_mode, outputs, _stringify_exception
            )
            event_properties["$ai_is_error"] = True
            event_properties = self._capture_exception_and_update_properties(
                outputs, event_properties, self._options
            )

        elif outputs is not None:
            # Redaction only walks plain containers, so dump messages first.
            # The event gets the same dict either way: capture dumps them too.
            output_state = (
                outputs.model_dump() if isinstance(outputs, BaseMessage) else outputs
            )
            event_properties["$ai_output_state"] = with_privacy_mode(
                self._ph_client,
                self._privacy_mode,
                finalize_ai_content(output_state, self._ph_client),
            )
            if (
                run.span_type == "tool"
                and isinstance(outputs, ToolMessage)
                and outputs.status == "error"
            ):
                # A tool error handled by `handle_tool_error` ends the run
                # normally, with the error as a ToolMessage. Only the tool's own
                # span is the error, not a chain that returns the message.
                event_properties["$ai_is_error"] = True
                event_properties["$ai_error"] = _format_tool_error(
                    self._ph_client, self._privacy_mode, outputs.content
                )

        resolved_distinct_id = _resolve_distinct_id(self._distinct_id)
        _capture_ai_event(
            self._ph_client,
            event_name,
            distinct_id=resolved_distinct_id
            if resolved_distinct_id is not None
            else run_id,
            properties=event_properties,
            groups=self._groups,
            personless=resolved_distinct_id is None,
            options=self._options,
        )

    def _capture_exception_and_update_properties(
        self,
        exception: BaseException,
        event_properties: Dict[str, Any],
        options: Dict[str, Any],
    ) -> Dict[str, Any]:
        # An `$exception` event carries the message and stack, which echo prompts and output.
        if not getattr(
            self._ph_client, "enable_exception_autocapture", False
        ) or _privacy_mode_enabled(self._ph_client, self._privacy_mode):
            return event_properties

        exception_options = dict(options)
        resolved_distinct_id = _resolve_distinct_id(self._distinct_id)
        if resolved_distinct_id is None:
            # Matches the AI event: without a user, person processing stays off.
            exception_options["process_person_profile"] = False
        exception_id = self._ph_client.capture_exception(
            exception,
            distinct_id=resolved_distinct_id
            if resolved_distinct_id is not None
            else self._distinct_id,
            groups=self._groups,
            properties=event_properties,
            options=exception_options or None,
        )
        if exception_id:
            event_properties["$exception_event_id"] = exception_id
        # before_send can enable privacy mode even when it drops the exception.
        if _privacy_mode_enabled(self._ph_client, self._privacy_mode):
            for key in {"$ai_input", "$ai_input_state"} & event_properties.keys():
                event_properties[key] = None
            event_properties["$ai_error"] = _format_ai_error(
                self._ph_client, self._privacy_mode, exception, _stringify_exception
            )
        return event_properties

    def _pop_run_and_capture_generation(
        self,
        run_id: UUID,
        parent_run_id: Optional[UUID],
        response: Union[LLMResult, BaseException],
    ):
        trace_id = self._get_trace_id(run_id)
        self._pop_parent_of_run(run_id)
        run = self._pop_run_metadata(run_id)
        if not run:
            return
        if not isinstance(run, GenerationMetadata):
            log.warning(
                f"Run {run_id} is not a generation, but attempted to be captured as a generation."
            )
            return
        self._capture_generation(
            trace_id,
            run_id,
            run,
            response,
            self._get_parent_run_id(trace_id, run_id, parent_run_id),
        )

    def _capture_generation(
        self,
        trace_id: Any,
        run_id: UUID,
        run: GenerationMetadata,
        output: Union[LLMResult, BaseException],
        parent_run_id: Optional[UUID] = None,
        include_parent_id: bool = True,
    ):
        # The served tier comes from the response, because a requested tier can be refused.
        model_params = run.model_params
        served_tier = None
        if isinstance(output, LLMResult):
            served_tier = _get_served_tier(output)
            if served_tier is not None:
                model_params = {**(model_params or {}), "service_tier": served_tier}

        event_properties = {
            "$ai_trace_id": trace_id,
            "$ai_span_id": run_id,
            "$ai_span_name": run.name,
            "$ai_provider": run.provider,
            "$ai_model": run.model,
            "$ai_model_parameters": model_params,
            # The explicit served-tier signal cost processing prices from.
            **({"$ai_service_tier": served_tier} if served_tier is not None else {}),
            "$ai_input": with_privacy_mode(
                self._ph_client,
                self._privacy_mode,
                finalize_ai_content(run.input, self._ph_client),
            ),
            "$ai_http_status": 200,
            "$ai_latency": run.latency,
            "$ai_base_url": run.base_url,
            "$ai_framework": "langchain",
        }
        if include_parent_id:
            event_properties["$ai_parent_id"] = parent_run_id

        warn_if_posthog_ai_gateway(run.base_url)

        if isinstance(run.posthog_properties, dict):
            event_properties.update(run.posthog_properties)

        if run.tools:
            event_properties["$ai_tools"] = _redact_mcp_tool_credentials(run.tools)

        if self._properties:
            event_properties.update(self._properties)

        if isinstance(output, BaseException):
            event_properties["$ai_http_status"] = _get_http_status(output)
            event_properties["$ai_error"] = _format_ai_error(
                self._ph_client, self._privacy_mode, output, _stringify_exception
            )
            event_properties["$ai_is_error"] = True

            event_properties = self._capture_exception_and_update_properties(
                output,
                event_properties,
                # The handler's options win over the run's, like its properties.
                {**_ai_event_options(run.posthog_options), **self._options},
            )
        else:
            # Add usage
            usage = _parse_usage(output, run.provider, run.model)
            # Omitted when the provider never reported a count: absent means
            # unknown, 0 is a report of nothing.
            if usage.input_tokens is not None:
                event_properties["$ai_input_tokens"] = usage.input_tokens
            if usage.output_tokens is not None:
                event_properties["$ai_output_tokens"] = usage.output_tokens
            if usage.cache_write_tokens is not None:
                event_properties["$ai_cache_creation_input_tokens"] = (
                    usage.cache_write_tokens
                )
            if (
                usage.cache_write_5m_tokens is not None
                and usage.cache_write_1h_tokens is not None
            ):
                event_properties["$ai_cache_creation_5m_input_tokens"] = (
                    usage.cache_write_5m_tokens
                )
                event_properties["$ai_cache_creation_1h_input_tokens"] = (
                    usage.cache_write_1h_tokens
                )
            if usage.cache_read_tokens is not None:
                event_properties["$ai_cache_read_input_tokens"] = (
                    usage.cache_read_tokens
                )
            if usage.reasoning_tokens is not None:
                event_properties["$ai_reasoning_tokens"] = usage.reasoning_tokens
            if usage.web_search_count is not None and usage.web_search_count > 0:
                event_properties["$ai_web_search_count"] = usage.web_search_count

            # Generation results
            generation_result = output.generations[-1]
            if isinstance(generation_result[-1], ChatGeneration):
                completions = [
                    _convert_message_to_dict(cast(ChatGeneration, generation).message)
                    for generation in generation_result
                ]
            else:
                completions = [
                    _extract_raw_response(generation)
                    for generation in generation_result
                ]
            event_properties["$ai_output_choices"] = with_privacy_mode(
                self._ph_client,
                self._privacy_mode,
                finalize_ai_content(completions, self._ph_client),
            )

            # Extract the stop reason from the generation and its metadata
            if output.generations and output.generations[-1]:
                stop_reason = _extract_stop_reason(output.generations[-1][-1])
                if stop_reason is not None:
                    event_properties["$ai_stop_reason"] = stop_reason

        resolved_distinct_id = _resolve_distinct_id(self._distinct_id)
        _capture_ai_event(
            self._ph_client,
            "$ai_generation",
            distinct_id=resolved_distinct_id
            if resolved_distinct_id is not None
            else trace_id,
            properties=event_properties,
            groups=self._groups,
            personless=resolved_distinct_id is None,
            # The handler's options win over the run's, like its properties.
            options={**_ai_event_options(run.posthog_options), **self._options},
        )

    def _log_debug_event(
        self,
        event_name: str,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        **kwargs,
    ):
        log.debug(
            f"Event: {event_name}, run_id: {str(run_id)[:5]}, parent_run_id: {str(parent_run_id)[:5]}, kwargs: {kwargs}"
        )


def _extract_stop_reason(generation: Any) -> Optional[str]:
    """
    Providers report the stop reason on the message's `response_metadata` or in
    `generation_info`, under either spelling. The Responses API reports no
    finish reason at all, so a terminal status stands in for one.
    """
    metadata = getattr(getattr(generation, "message", None), "response_metadata", None)
    info = getattr(generation, "generation_info", None)

    for source in (metadata, info):
        for key in ("finish_reason", "stop_reason"):
            value = source.get(key) if isinstance(source, dict) else None
            if value is not None:
                return str(value)

    return _responses_stop_reason(metadata)


def _get_served_tier(output: LLMResult) -> Optional[str]:
    tier = (output.llm_output or {}).get("service_tier")
    if tier is None and output.generations and output.generations[-1]:
        # Streamed and Responses API calls report the tier only on the message.
        message = getattr(output.generations[-1][-1], "message", None)
        metadata = getattr(message, "response_metadata", None)
        if isinstance(metadata, dict):
            tier = metadata.get("service_tier")
    return tier


def _extract_raw_response(last_response):
    """Extract the response from the last response of the LLM call."""
    # We return the text of the response if not empty
    if last_response.text is not None and last_response.text.strip() != "":
        return last_response.text.strip()
    elif hasattr(last_response, "message"):
        # Additional kwargs contains the response in case of tool usage
        return last_response.message.additional_kwargs
    else:
        # Not tool usage, some LLM responses can be simply empty
        return ""


def _convert_lc_tool_calls_to_oai(
    tool_calls: list[ToolCall],
) -> list[dict[str, Any]]:
    try:
        return [
            {
                "type": "function",
                "id": tool_call["id"],
                "function": {
                    "name": tool_call["name"],
                    "arguments": json.dumps(tool_call["args"]),
                },
            }
            for tool_call in tool_calls
        ]
    except KeyError:
        return tool_calls


def _convert_message_to_dict(message: BaseMessage) -> dict[str, Any]:
    # assistant message
    if isinstance(message, HumanMessage):
        message_dict = {"role": "user", "content": message.content}
    elif isinstance(message, AIMessage):
        message_dict = {"role": "assistant", "content": message.content}
        if message.tool_calls:
            message_dict["tool_calls"] = _convert_lc_tool_calls_to_oai(
                message.tool_calls
            )
    elif isinstance(message, SystemMessage):
        message_dict = {"role": "system", "content": message.content}
    elif isinstance(message, ToolMessage):
        message_dict = {
            "role": "tool",
            "content": message.content,
            "tool_call_id": message.tool_call_id,
        }
        if message.name:
            message_dict["name"] = message.name
        if message.status == "error":
            message_dict["status"] = message.status
    elif isinstance(message, FunctionMessage):
        message_dict = {"role": "function", "content": message.content}
    else:
        message_dict = {"role": message.type, "content": str(message.content)}

    if message.additional_kwargs:
        message_dict.update(message.additional_kwargs)

    if "content" in message_dict and not message_dict["content"]:
        message_dict["content"] = ""

    return message_dict


@dataclass
class ModelUsage:
    input_tokens: Optional[int]
    output_tokens: Optional[int]
    cache_write_tokens: Optional[int]
    cache_read_tokens: Optional[int]
    reasoning_tokens: Optional[int]
    cache_write_5m_tokens: Optional[int] = None
    cache_write_1h_tokens: Optional[int] = None
    web_search_count: Optional[int] = None


def _extract_web_search_requests(usage: Union[BaseModel, dict]) -> Optional[int]:
    if isinstance(usage, BaseModel):
        usage = usage.__dict__
    server_tool_use = usage.get("server_tool_use")
    web_search_requests = (
        server_tool_use.get("web_search_requests")
        if isinstance(server_tool_use, dict)
        else getattr(server_tool_use, "web_search_requests", None)
    )
    if isinstance(web_search_requests, int) and not isinstance(
        web_search_requests, bool
    ):
        return web_search_requests
    return None


def _extract_thinking_tokens(usage: Any) -> Optional[int]:
    if isinstance(usage, BaseModel):
        usage = usage.__dict__
    if not isinstance(usage, dict):
        return None
    details = usage.get("output_tokens_details")
    thinking = (
        details.get("thinking_tokens")
        if isinstance(details, dict)
        else getattr(details, "thinking_tokens", None)
    )
    if isinstance(thinking, int) and not isinstance(thinking, bool) and thinking > 0:
        return thinking
    return None


def _get_token_detail(details: dict, key: str) -> Optional[int]:
    # langchain-openai prefixes these keys with the tier on flex and priority calls.
    for name in (key, f"flex_{key}", f"priority_{key}"):
        if details.get(name) is not None:
            return details[name]
    return None


def _parse_usage_model(
    usage: Union[BaseModel, dict],
    provider: Optional[str] = None,
    model: Optional[str] = None,
) -> ModelUsage:
    if isinstance(usage, BaseModel):
        usage = usage.__dict__

    conversion_list = [
        # https://pypi.org/project/langchain-anthropic/ (works also for Bedrock-Anthropic)
        ("input_tokens", "input"),
        ("output_tokens", "output"),
        ("cache_creation_input_tokens", "cache_write"),
        ("cache_read_input_tokens", "cache_read"),
        # https://cloud.google.com/vertex-ai/generative-ai/docs/multimodal/get-token-count
        ("prompt_token_count", "input"),
        ("candidates_token_count", "output"),
        ("cached_content_token_count", "cache_read"),
        ("thoughts_token_count", "reasoning"),
        # Bedrock: https://docs.aws.amazon.com/bedrock/latest/userguide/monitoring-cw.html#runtime-cloudwatch-metrics
        ("inputTokenCount", "input"),
        ("outputTokenCount", "output"),
        ("cacheCreationInputTokenCount", "cache_write"),
        ("cacheReadInputTokenCount", "cache_read"),
        # Bedrock Anthropic
        ("prompt_tokens", "input"),
        ("completion_tokens", "output"),
        ("cache_creation_input_tokens", "cache_write"),
        ("cache_read_input_tokens", "cache_read"),
        # langchain-ibm https://pypi.org/project/langchain-ibm/
        ("input_token_count", "input"),
        ("generated_token_count", "output"),
    ]

    parsed_usage = {}
    for model_key, type_key in conversion_list:
        if model_key in usage:
            captured_count = usage[model_key]
            final_count = (
                sum(captured_count)
                if isinstance(captured_count, list)
                else captured_count
            )  # For Bedrock, the token count is a list when streamed

            parsed_usage[type_key] = final_count

    # Caching (OpenAI & langchain 0.3.9+)
    if "input_token_details" in usage and isinstance(
        usage["input_token_details"], dict
    ):
        input_token_details = usage["input_token_details"]
        parsed_usage["cache_write"] = _get_token_detail(
            input_token_details, "cache_creation"
        )
        cache_write_ttl = _extract_cache_creation_ttl_breakdown(input_token_details)
        if cache_write_ttl is not None:
            cache_write_5m, cache_write_1h = cache_write_ttl
            parsed_usage["cache_write_5m"] = cache_write_5m
            parsed_usage["cache_write_1h"] = cache_write_1h
            parsed_usage["cache_write"] = cache_write_5m + cache_write_1h
        parsed_usage["cache_read"] = _get_token_detail(
            input_token_details, "cache_read"
        )

    # Reasoning (OpenAI & langchain 0.3.9+)
    if "output_token_details" in usage and isinstance(
        usage["output_token_details"], dict
    ):
        parsed_usage["reasoning"] = _get_token_detail(
            usage["output_token_details"], "reasoning"
        )

    # Anthropic reports the exact number of web searches of a response
    web_search_requests = _extract_web_search_requests(usage)
    if web_search_requests is not None:
        parsed_usage["web_search"] = web_search_requests

    field_mapping = {
        "input": "input_tokens",
        "output": "output_tokens",
        "cache_write": "cache_write_tokens",
        "cache_read": "cache_read_tokens",
        "reasoning": "reasoning_tokens",
    }
    normalized_usage = ModelUsage(
        **{
            dataclass_key: parsed_usage.get(mapped_key)
            for mapped_key, dataclass_key in field_mapping.items()
        },
        cache_write_5m_tokens=parsed_usage.get("cache_write_5m"),
        cache_write_1h_tokens=parsed_usage.get("cache_write_1h"),
        web_search_count=parsed_usage.get("web_search"),
    )
    # For Anthropic providers, LangChain reports input_tokens as the sum of all input tokens.
    # Our cost calculation expects them to be separate for Anthropic, so we subtract cache tokens.
    # Both cache_read and cache_write tokens should be subtracted since Anthropic's raw API
    # reports input_tokens as tokens NOT read from or used to create a cache.
    # For other providers (OpenAI, etc.), input_tokens already excludes cache tokens as expected.
    # Match logic consistent with plugin-server: exact match on provider, substring
    # match on model, or a Claude model under another provider (e.g. Vertex AI)
    is_anthropic = False
    if provider and provider.lower() == "anthropic":
        is_anthropic = True
    elif model and ("anthropic" in model.lower() or model.lower().startswith("claude")):
        is_anthropic = True

    if is_anthropic and normalized_usage.input_tokens:
        cache_tokens = (normalized_usage.cache_read_tokens or 0) + (
            normalized_usage.cache_write_tokens or 0
        )
        if cache_tokens > 0:
            normalized_usage.input_tokens = max(
                normalized_usage.input_tokens - cache_tokens, 0
            )

    # PostHog prices Gemini reasoning on top of the output count, as the Gemini
    # wrapper reports it. langchain-google-genai folds thoughts_token_count into
    # output_tokens, so take it back out. Other integrations (ChatVertexAI, older
    # langchain-google-genai) report candidates only, which the totals show:
    # input and output only reach total_tokens when reasoning is in the output.
    is_gemini = bool(model and "gemini" in model.lower())
    total_tokens = usage.get("total_tokens")
    reasoning_in_output = (
        isinstance(total_tokens, int)
        and total_tokens > 0
        and isinstance(normalized_usage.input_tokens, int)
        and isinstance(normalized_usage.output_tokens, int)
        and normalized_usage.input_tokens + normalized_usage.output_tokens
        >= total_tokens
    )
    if (
        is_gemini
        and reasoning_in_output
        and normalized_usage.output_tokens
        and normalized_usage.reasoning_tokens
    ):
        normalized_usage.output_tokens = max(
            normalized_usage.output_tokens - normalized_usage.reasoning_tokens, 0
        )

    # Anthropic counts thinking inside output_tokens, so it is not subtracted.
    if normalized_usage.reasoning_tokens is None:
        normalized_usage.reasoning_tokens = _extract_thinking_tokens(usage)
    return normalized_usage


def _parse_usage(
    response: LLMResult, provider: Optional[str] = None, model: Optional[str] = None
) -> ModelUsage:
    # langchain-anthropic uses the usage field
    llm_usage_keys = ["token_usage", "usage"]
    llm_usage: ModelUsage = ModelUsage(
        input_tokens=None,
        output_tokens=None,
        cache_write_tokens=None,
        cache_read_tokens=None,
        reasoning_tokens=None,
    )

    # The generations loop below can replace the llm_output usage, which is the
    # only place langchain-anthropic reports server_tool_use, so read it here.
    web_search_count: Optional[int] = None

    if response.llm_output is not None:
        for key in llm_usage_keys:
            if response.llm_output.get(key):
                llm_usage = _parse_usage_model(
                    response.llm_output[key], provider, model
                )
                web_search_count = _extract_web_search_requests(
                    response.llm_output[key]
                )
                break

    if hasattr(response, "generations"):
        for generation in response.generations:
            if "usage" in generation:
                llm_usage = _parse_usage_model(generation["usage"], provider, model)
                break

            for generation_chunk in generation:
                if generation_chunk.generation_info and (
                    "usage_metadata" in generation_chunk.generation_info
                ):
                    llm_usage = _parse_usage_model(
                        generation_chunk.generation_info["usage_metadata"],
                        provider,
                        model,
                    )
                    break

                message_chunk = getattr(generation_chunk, "message", {})
                response_metadata = getattr(message_chunk, "response_metadata", {})

                bedrock_anthropic_usage = (
                    response_metadata.get("usage", None)  # for Bedrock-Anthropic
                    if isinstance(response_metadata, dict)
                    else None
                )
                bedrock_titan_usage = (
                    response_metadata.get(
                        "amazon-bedrock-invocationMetrics", None
                    )  # for Bedrock-Titan
                    if isinstance(response_metadata, dict)
                    else None
                )
                # LangChain's standard usage, which also covers Ollama
                usage_metadata = getattr(message_chunk, "usage_metadata", None)

                # Prefer the standard usage: its input_tokens include cache reads
                # and writes, as the Anthropic subtraction in _parse_usage_model
                # expects. ChatAnthropic also copies the raw API usage, whose
                # input_tokens already exclude the cache, into response_metadata.
                chunk_usage = (
                    usage_metadata or bedrock_anthropic_usage or bedrock_titan_usage
                )
                if chunk_usage:
                    llm_usage = _parse_usage_model(chunk_usage, provider, model)
                    # langchain-anthropic before 1.5.5 leaves thinking tokens out of usage_metadata.
                    if llm_usage.reasoning_tokens is None:
                        llm_usage.reasoning_tokens = _extract_thinking_tokens(
                            bedrock_anthropic_usage
                        )
                    break

    if llm_usage.web_search_count is None:
        llm_usage.web_search_count = web_search_count

    return llm_usage


def _get_http_status(error: BaseException) -> int:
    # OpenAI: https://github.com/openai/openai-python/blob/main/src/openai/_exceptions.py
    # Anthropic: https://github.com/anthropics/anthropic-sdk-python/blob/main/src/anthropic/_exceptions.py
    # Google: https://github.com/googleapis/python-api-core/blob/main/google/api_core/exceptions.py
    # `code` is a string on some errors (OpenAI's "rate_limit_exceeded"), so only ints count
    for attribute in ("status_code", "code"):
        value = getattr(error, attribute, None)
        if isinstance(value, int) and not isinstance(value, bool):
            if attribute == "status_code":
                return _stream_error_event_status(error, value)
            return value
    return 0


def _get_langchain_run_name(
    serialized: Optional[Dict[str, Any]], **kwargs: Any
) -> Optional[str]:
    """Retrieve the name of a serialized LangChain runnable.

    The prioritization for the determination of the run name is as follows:
    - The value assigned to the "name" key in `kwargs`.
    - The value assigned to the "name" key in `serialized`.
    - The last entry of the value assigned to the "id" key in `serialized`.
    - "<unknown>".

    Args:
        serialized (Optional[Dict[str, Any]]): A dictionary containing the runnable's serialized data.
        **kwargs (Any): Additional keyword arguments, potentially including the 'name' override.

    Returns:
        str: The determined name of the Langchain runnable.
    """
    if "name" in kwargs and kwargs["name"] is not None:
        return kwargs["name"]
    if serialized is None:
        return None
    try:
        return serialized["name"]
    except (KeyError, TypeError):
        pass
    try:
        return serialized["id"][-1]
    except (KeyError, TypeError):
        pass
    return None


def _is_langgraph_control_flow(value: Any, is_root: bool) -> bool:
    """Whether LangGraph raised `value` to pause a run or hand it off."""
    # Looked up, not imported: LangGraph is optional, and is loaded if it raised.
    errors = sys.modules.get("langgraph.errors")
    bubble_up = getattr(errors, "GraphBubbleUp", None)
    if bubble_up is None or not isinstance(value, bubble_up):
        return False
    # A handoff that leaves the root run had no parent graph to take it, so the
    # caller gets it as an exception. A pause is not a failure at any depth.
    parent_command = getattr(errors, "ParentCommand", None)
    return not (
        is_root and parent_command is not None and isinstance(value, parent_command)
    )


def _pending_interrupts(error: BaseException) -> List[Dict[str, Any]]:
    """The interrupts a `GraphInterrupt` carries. Other control flow has none."""
    errors = sys.modules.get("langgraph.errors")
    graph_interrupt = getattr(errors, "GraphInterrupt", None)
    if graph_interrupt is None or not isinstance(error, graph_interrupt):
        return []
    # Plain dicts, so that media redaction can walk the values.
    pending = error.args[0] if error.args else None
    if not isinstance(pending, (list, tuple)):
        return []
    # Older LangGraph interrupts have no `id`, and code can raise with any value.
    return [
        {"value": item.value, "id": getattr(item, "id", None)}
        for item in pending
        if hasattr(item, "value")
    ]


def _stringify_exception(exception: BaseException) -> str:
    description = str(exception)
    if description:
        return f"{exception.__class__.__name__}: {description}"
    return exception.__class__.__name__
