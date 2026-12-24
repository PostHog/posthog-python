import asyncio
import copy
import functools
import json
import logging
import re
import sys
import time
import uuid
from contextvars import ContextVar
from typing import (
    Any,
    Callable,
    Concatenate,
    Dict,
    List,
    Optional,
    ParamSpec,
    Protocol,
    Tuple,
    TypeVar,
    cast,
)

from posthog import get_tags, identify_context, new_context, setup, tag, contexts
from posthog.ai.gateway import warn_if_posthog_ai_gateway
from posthog.ai.sanitization import redact_media
from posthog.ai.sanitization import sanitize_messages  # noqa: F401 -- re-exported for back-compat
from posthog.ai.types import FormattedMessage, StreamingEventData, TokenUsage
from posthog.client import Client as PostHogClient, _explicit_distinct_id

from ..version import VERSION as _POSTHOG_VERSION


_AI_LIB_PROPERTIES = {
    "$ai_lib": "posthog-ai",
    "$ai_lib_version": _POSTHOG_VERSION,
}

_TOKEN_PROPERTY_KEYS = frozenset(
    {
        "$ai_input_tokens",
        "$ai_output_tokens",
        "$ai_cache_read_input_tokens",
        "$ai_cache_creation_input_tokens",
        "$ai_cache_creation_5m_input_tokens",
        "$ai_cache_creation_1h_input_tokens",
        "$ai_total_tokens",
        "$ai_reasoning_tokens",
    }
)


def _extract_cache_creation_ttl_breakdown(
    token_details: Any,
) -> Optional[Tuple[int, int]]:
    """Return a usable cache-write TTL pair from LangChain input token details."""
    if not isinstance(token_details, dict):
        return None

    values = (
        token_details.get("ephemeral_5m_input_tokens"),
        token_details.get("ephemeral_1h_input_tokens"),
    )
    if not any(value is not None for value in values) or not all(
        isinstance(value, int) and not isinstance(value, bool) and value >= 0
        for value in values
        if value is not None
    ):
        return None

    breakdown = (values[0] or 0, values[1] or 0)
    return breakdown if sum(breakdown) > 0 else None


# Caller-supplied counts in these keys may follow either cache convention, so
# the SDK's declaration of its own usage numbers no longer applies to them.
_INPUT_OR_CACHE_TOKEN_KEYS = frozenset(
    {
        "$ai_input_tokens",
        "$ai_cache_read_input_tokens",
        "$ai_cache_creation_input_tokens",
        "$ai_cache_creation_5m_input_tokens",
        "$ai_cache_creation_1h_input_tokens",
    }
)


def _sdk_cache_reporting_exclusive(
    usage: TokenUsage, posthog_properties: Optional[Dict[str, Any]]
) -> Optional[bool]:
    """The SDK's cache convention for an event, or None when it must not be sent.

    A caller's own `$ai_cache_reporting_exclusive` wins, and a caller passing
    input or cache token counts through `posthog_properties` reports them in a
    convention the SDK doesn't know, so it declares nothing.
    """
    declared = usage.get("cache_reporting_exclusive")
    if declared is None or not posthog_properties:
        return declared
    if "$ai_cache_reporting_exclusive" in posthog_properties or any(
        key in posthog_properties for key in _INPUT_OR_CACHE_TOKEN_KEYS
    ):
        return None
    return declared


def _get_tokens_source(
    sdk_tags: Dict[str, Any], posthog_properties: Optional[Dict[str, Any]]
) -> str:
    if posthog_properties and any(
        key in posthog_properties for key in _TOKEN_PROPERTY_KEYS
    ):
        return "passthrough"
    return "sdk"


def _user_distinct_id(distinct_id: Any) -> Any:
    """The caller's distinct id as given, or None when it is missing, empty or whitespace."""
    return distinct_id if _explicit_distinct_id(distinct_id) is not None else None


def _resolve_distinct_id(distinct_id: Any) -> Any:
    """Return the caller's distinct id, active context distinct id, or None."""
    explicit = _user_distinct_id(distinct_id)
    if explicit is not None:
        return explicit
    return _user_distinct_id(contexts.get_context_distinct_id())


def _ai_event_options(value: Any) -> Dict[str, Any]:
    """Return a copy of a caller's ``posthog_options``, or ``{}`` when it is not a dict."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        logging.getLogger("posthog").warning(
            "posthog_options must be a dict, got %s. Sending the event without them.",
            type(value).__name__,
        )
        return {}
    return dict(value)


def _is_global_client(ph_client: Any) -> bool:
    # Read at call time because the application can create or replace the global client later.
    from .. import default_client

    return default_client is not None and ph_client is default_client


def _apply_module_capture_limits(ph_client: Any) -> bool:
    """Apply module settings that restrict capture to the global client, and
    return whether the client may capture.

    An integration keeps the global client from when it was built, and only
    ``setup()`` copies later module settings to that client. ``setup()`` can also
    loosen settings that the application set on the client itself, so this
    applies only the settings that restrict capture, and keeps a ``before_send``
    that the module didn't set.
    """
    if not _is_global_client(ph_client):
        return True
    from .. import before_send, disabled

    applied = ph_client._module_before_send
    if before_send is not applied and (
        ph_client.before_send is None or ph_client.before_send is applied
    ):
        ph_client._set_before_send(before_send)
        ph_client._module_before_send = before_send
    return not disabled


def _capture_ai_event(ph_client, event: str, *, personless: bool = False, **kwargs):
    """Capture a wrapper-emitted AI event with the PostHog AI library identity.

    ``options`` are the caller's per-event options. ``personless`` marks an
    event whose distinct ID is a fallback, such as a trace ID, not a real user.
    """
    if not _apply_module_capture_limits(ph_client):
        return None
    kwargs["properties"] = {
        **_AI_LIB_PROPERTIES,
        **(kwargs.get("properties") or {}),
    }
    options = _ai_event_options(kwargs.pop("options", None))
    if personless:
        # Set last, so it beats the caller's options as well as legacy
        # properties and global or context options: a person profile for a
        # fallback ID is always wrong. before_send can still change it.
        options["process_person_profile"] = False
    if options:
        kwargs["options"] = options
    return ph_client.capture_ai(event=event, **kwargs)


class _AICaptureDisabled:
    """Stands in for a client without ``capture_ai``: AI events are dropped, and
    every other attribute comes from the client."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def capture_ai(self, *args: Any, **kwargs: Any) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


_client_being_copied: ContextVar[Optional[PostHogClient]] = ContextVar(
    "_client_being_copied", default=None
)


def _resolve_ai_client(posthog_client: Optional[PostHogClient]) -> PostHogClient:
    """Return the client an AI integration sends through, or the global client.

    While a wrapped provider client is being copied, the copy gets the
    original's client instead of the global one.

    The check runs when the integration is built, so the error log appears at
    setup. A client object without ``capture_ai`` turns AI capture off for the
    integration, and provider calls still work.
    """
    client = posthog_client or _client_being_copied.get() or setup()
    if not callable(getattr(client, "capture_ai", None)):
        logging.getLogger("posthog").error(
            "The PostHog client for an AI integration must implement capture_ai(). "
            "AI events from this integration are not captured."
        )
        return cast(PostHogClient, _AICaptureDisabled(client))
    return client


class _HasPostHogClient(Protocol):
    _ph_client: PostHogClient


_P = ParamSpec("_P")
_ClientT = TypeVar("_ClientT", bound=_HasPostHogClient)


def _keep_posthog_client(
    provider_copy: Callable[[], Callable[Concatenate[Any, _P], object]],
) -> Callable[Concatenate[_ClientT, _P], _ClientT]:
    """Provider SDKs build a copy through the constructor without ``posthog_client``,
    so without this the copy would capture through the global client.

    ``provider_copy`` is resolved on each call because older SDK versions lack
    ``copy`` on some clients, and the wrapper modules must still import there.
    """

    def copy_keeping_posthog_client(
        self: _ClientT, *args: _P.args, **kwargs: _P.kwargs
    ) -> _ClientT:
        token = _client_being_copied.set(self._ph_client)
        try:
            return cast(_ClientT, provider_copy()(self, *args, **kwargs))
        finally:
            _client_being_copied.reset(token)

    return copy_keeping_posthog_client


def _capture_processor_event(
    ph_client: Any,
    event: str,
    properties: Dict[str, Any],
    *,
    default_properties: Optional[Dict[str, Any]] = None,
    distinct_id: Optional[str] = None,
    groups: Optional[Dict[str, Any]] = None,
    personless: bool = False,
    options: Optional[Dict[str, Any]] = None,
    default_options: Optional[Dict[str, Any]] = None,
) -> None:
    """Apply the shared capture policy used by AI SDK processors.

    ``default_options`` win over ``options`` key by key, like
    ``default_properties`` over ``properties``.
    """
    try:
        if not callable(getattr(ph_client, "capture_ai", None)):
            return

        _capture_ai_event(
            ph_client,
            event,
            distinct_id=(
                distinct_id if _user_distinct_id(distinct_id) is not None else "unknown"
            ),
            properties={**properties, **(default_properties or {})},
            groups=groups,
            personless=personless,
            options={
                **_ai_event_options(options),
                **_ai_event_options(default_options),
            },
        )
    except Exception as exc:
        logging.getLogger("posthog").debug("Failed to capture PostHog event: %s", exc)


def serialize_raw_usage(raw_usage: Any) -> Optional[Dict[str, Any]]:
    """
    Convert raw provider usage objects to JSON-serializable dicts.

    Handles Pydantic models (OpenAI/Anthropic) and protobuf-like objects (Gemini)
    with a fallback chain to ensure we never pass unserializable objects to PostHog.

    Args:
        raw_usage: Raw usage object from provider SDK

    Returns:
        Plain dict or None if conversion fails
    """
    if raw_usage is None:
        return None

    # Already a dict
    if isinstance(raw_usage, dict):
        return raw_usage

    # Try Pydantic model_dump() (OpenAI/Anthropic)
    if hasattr(raw_usage, "model_dump") and callable(raw_usage.model_dump):
        try:
            return raw_usage.model_dump()
        except Exception:
            pass

    # Try to_dict() (some protobuf objects)
    if hasattr(raw_usage, "to_dict") and callable(raw_usage.to_dict):
        try:
            return raw_usage.to_dict()
        except Exception:
            pass

    # Try __dict__ / vars() for simple objects
    try:
        return vars(raw_usage)
    except Exception:
        pass

    # Last resort: convert to string representation
    # This ensures we always return something rather than failing
    try:
        return {"_raw": str(raw_usage)}
    except Exception:
        return None


def merge_usage_stats(
    target: TokenUsage, source: TokenUsage, mode: str = "incremental"
) -> None:
    """
    Merge streaming usage statistics into target dict, handling None values.

    Supports two modes:
    - "incremental": Add source values to target (for APIs that report new tokens)
    - "cumulative": Replace target with source values (for APIs that report totals)

    Args:
        target: Dictionary to update with usage stats
        source: TokenUsage that may contain None values
        mode: Either "incremental" or "cumulative"
    """
    if mode == "incremental":
        # Add new values to existing totals
        source_input = source.get("input_tokens")
        if source_input is not None:
            current = target.get("input_tokens") or 0
            target["input_tokens"] = current + source_input

        source_output = source.get("output_tokens")
        if source_output is not None:
            current = target.get("output_tokens") or 0
            target["output_tokens"] = current + source_output

        source_cache_read = source.get("cache_read_input_tokens")
        if source_cache_read is not None:
            current = target.get("cache_read_input_tokens") or 0
            target["cache_read_input_tokens"] = current + source_cache_read

        source_cache_creation = source.get("cache_creation_input_tokens")
        if source_cache_creation is not None:
            current = target.get("cache_creation_input_tokens") or 0
            target["cache_creation_input_tokens"] = current + source_cache_creation

        source_reasoning = source.get("reasoning_tokens")
        if source_reasoning is not None:
            current = target.get("reasoning_tokens") or 0
            target["reasoning_tokens"] = current + source_reasoning

        source_web_search = source.get("web_search_count")
        if source_web_search is not None:
            current = target.get("web_search_count") or 0
            target["web_search_count"] = max(current, source_web_search)

        # Carried across, never accumulated: this describes the provider's accounting
        # model, so it is the same on every chunk.
        source_exclusive = source.get("cache_reporting_exclusive")
        if source_exclusive is not None:
            target["cache_reporting_exclusive"] = source_exclusive

        # Merge raw_usage to avoid losing data from earlier events
        # For Anthropic streaming: message_start has input tokens, message_delta has output
        # Note: raw_usage is already serialized by converters, so it's a dict
        source_raw_usage = source.get("raw_usage")
        if source_raw_usage is not None and isinstance(source_raw_usage, dict):
            current_raw_value = target.get("raw_usage")
            current_raw: Dict[str, Any] = (
                current_raw_value if isinstance(current_raw_value, dict) else {}
            )
            target["raw_usage"] = {**current_raw, **source_raw_usage}

    elif mode == "cumulative":
        # Replace with latest values (already cumulative)
        if source.get("input_tokens") is not None:
            target["input_tokens"] = source["input_tokens"]
        if source.get("output_tokens") is not None:
            target["output_tokens"] = source["output_tokens"]
        if source.get("cache_read_input_tokens") is not None:
            target["cache_read_input_tokens"] = source["cache_read_input_tokens"]
        if source.get("cache_creation_input_tokens") is not None:
            target["cache_creation_input_tokens"] = source[
                "cache_creation_input_tokens"
            ]
        if source.get("reasoning_tokens") is not None:
            target["reasoning_tokens"] = source["reasoning_tokens"]
        if source.get("web_search_count") is not None:
            target["web_search_count"] = source["web_search_count"]
        if source.get("cache_reporting_exclusive") is not None:
            target["cache_reporting_exclusive"] = source["cache_reporting_exclusive"]
        # Note: raw_usage is already serialized by converters, so it's a dict
        if source.get("raw_usage") is not None:
            target["raw_usage"] = source["raw_usage"]

    else:
        raise ValueError(f"Invalid mode: {mode}. Must be 'incremental' or 'cumulative'")


def get_model_params(
    kwargs: Dict[str, Any], served_service_tier: Optional[str] = None
) -> Dict[str, Any]:
    """
    Extracts model parameters from the kwargs dictionary. The service tier comes
    from the response instead, because a requested tier can be refused.
    """
    model_params = {}
    for param in [
        "temperature",
        "max_tokens",  # Deprecated field
        "max_completion_tokens",
        "top_p",
        "frequency_penalty",
        "presence_penalty",
        "n",
        "stop",
        "stream",  # OpenAI-specific field
        "streaming",  # Anthropic-specific field
    ]:
        if param in kwargs and kwargs[param] is not None:
            model_params[param] = kwargs[param]
    if served_service_tier is not None:
        model_params["service_tier"] = served_service_tier
    return model_params


def get_usage(response, provider: str) -> TokenUsage:
    """
    Extract usage statistics from response based on provider.
    Delegates to provider-specific converter functions.
    """
    if provider == "anthropic":
        from posthog.ai.anthropic.anthropic_converter import (
            extract_anthropic_usage_from_response,
        )

        return extract_anthropic_usage_from_response(response)
    elif provider == "openai":
        from posthog.ai.openai.openai_converter import (
            extract_openai_usage_from_response,
        )

        return extract_openai_usage_from_response(response)
    elif provider == "gemini":
        from posthog.ai.gemini.gemini_converter import (
            extract_gemini_usage_from_response,
        )

        return extract_gemini_usage_from_response(response)

    return TokenUsage()


def format_response(response, provider: str):
    """
    Format a regular (non-streaming) response.
    """
    if provider == "anthropic":
        from posthog.ai.anthropic.anthropic_converter import format_anthropic_response

        return format_anthropic_response(response)
    elif provider == "openai":
        from posthog.ai.openai.openai_converter import format_openai_response

        return format_openai_response(response)
    elif provider == "gemini":
        from posthog.ai.gemini.gemini_converter import format_gemini_response

        return format_gemini_response(response)
    return []


# A Responses API run is only finished on these statuses; `queued` and
# `in_progress` are lifecycle states a background run passes through.
_TERMINAL_RESPONSE_STATUSES = frozenset(
    {"completed", "failed", "cancelled", "incomplete"}
)


def _read_response_field(source: Any, key: str) -> Any:
    return source.get(key) if isinstance(source, dict) else getattr(source, key, None)


def _responses_stop_reason(response: Any) -> Optional[str]:
    """
    Map a Responses API outcome to a `$ai_stop_reason`: an incomplete run is
    named by what cut it short (`incomplete_details.reason`, e.g.
    `max_output_tokens`), the other terminal statuses stand for themselves,
    and a non-terminal status yields None. Accepts an SDK response object or
    a LangChain `response_metadata` dict.
    """
    status = _read_response_field(response, "status")
    if not isinstance(status, str) or status not in _TERMINAL_RESPONSE_STATUSES:
        return None
    details = _read_response_field(response, "incomplete_details")
    reason = _read_response_field(details, "reason")
    if status == "incomplete" and isinstance(reason, str) and reason:
        return reason
    return status


def extract_stop_reason(response: Any, provider: str) -> Optional[str]:
    """Extract stop reason from response based on provider."""
    if provider == "openai":
        from posthog.ai.openai.openai_converter import extract_openai_stop_reason

        return extract_openai_stop_reason(response)
    elif provider == "anthropic":
        from posthog.ai.anthropic.anthropic_converter import (
            extract_anthropic_stop_reason,
        )

        return extract_anthropic_stop_reason(response)
    elif provider == "gemini":
        from posthog.ai.gemini.gemini_converter import extract_gemini_stop_reason

        return extract_gemini_stop_reason(response)
    return None


def extract_available_tool_calls(provider: str, kwargs: Dict[str, Any]):
    """
    Extract available tool calls for the given provider.
    """
    if provider == "anthropic":
        from posthog.ai.anthropic.anthropic_converter import extract_anthropic_tools

        return extract_anthropic_tools(kwargs)
    elif provider == "gemini":
        from posthog.ai.gemini.gemini_converter import extract_gemini_tools

        return extract_gemini_tools(kwargs)
    elif provider == "openai":
        from posthog.ai.openai.openai_converter import extract_openai_tools

        return extract_openai_tools(kwargs)
    return None


def merge_system_prompt(
    kwargs: Dict[str, Any], provider: str
) -> List[FormattedMessage]:
    """
    Merge system prompts and format messages for the given provider.
    """
    if provider == "anthropic":
        from posthog.ai.anthropic.anthropic_converter import format_anthropic_input

        messages = kwargs.get("messages") or []
        system = kwargs.get("system")
        return format_anthropic_input(messages, system)
    elif provider == "gemini":
        from posthog.ai.gemini.gemini_converter import format_gemini_input_with_system

        contents = kwargs.get("contents", [])
        config = kwargs.get("config")
        return format_gemini_input_with_system(contents, config)
    elif provider == "openai":
        from posthog.ai.openai.openai_converter import format_openai_input

        # For OpenAI, handle both Chat Completions and Responses API
        messages_param = kwargs.get("messages")
        input_param = kwargs.get("input")

        # Get base formatted messages
        messages = format_openai_input(messages_param, input_param)

        # Check if system prompt is provided as a separate parameter
        if kwargs.get("system") is not None:
            has_system = any(msg.get("role") == "system" for msg in messages)
            if not has_system:
                system_msg = cast(
                    FormattedMessage,
                    {"role": "system", "content": kwargs.get("system")},
                )
                messages = [system_msg] + messages

        # For Responses API, add instructions to the system prompt if provided
        if kwargs.get("instructions") is not None:
            # Find the system message if it exists
            system_idx = next(
                (i for i, msg in enumerate(messages) if msg.get("role") == "system"),
                None,
            )

            if system_idx is not None:
                # Append instructions to existing system message
                system_content = messages[system_idx].get("content", "")
                messages[system_idx]["content"] = (
                    f"{system_content}\n\n{kwargs.get('instructions')}"
                )
            else:
                # Create a new system message with instructions
                instruction_msg = cast(
                    FormattedMessage,
                    {"role": "system", "content": kwargs.get("instructions")},
                )
                messages = [instruction_msg] + messages

        return messages

    # Default case - return empty list
    return []


# https://docs.anthropic.com/en/api/errors
_ANTHROPIC_ERROR_TYPE_STATUS = {
    "invalid_request_error": 400,
    "authentication_error": 401,
    "billing_error": 402,
    "permission_error": 403,
    "not_found_error": 404,
    "request_too_large": 413,
    "rate_limit_error": 429,
    "api_error": 500,
    "timeout_error": 504,
    "overloaded_error": 529,
}


def _stream_error_event_status(exc: BaseException, status: int) -> int:
    """Status of an error that arrived as an `error` event inside a stream.

    Anthropic sends errors that happen after a stream starts (such as
    overloaded_error) as an SSE `error` event, and its SDK raises them with the
    stream's own 200 status. Use the status that the error type stands for, or
    0 when it is unknown, so the event is not recorded as a 200.
    """
    if status < 400:
        body = getattr(exc, "body", None)
        error = body.get("error") if isinstance(body, dict) else None
        error_type = error.get("type") if isinstance(error, dict) else None
        if isinstance(error_type, str):
            return _ANTHROPIC_ERROR_TYPE_STATUS.get(error_type, 0)
        return 0
    return status


def _get_http_status(exc: BaseException) -> int:
    """HTTP status of an SDK exception, 0 when it has none.

    OpenAI and Anthropic errors carry `status_code`; google-genai's `APIError`
    carries the status as `code`.
    """
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return _stream_error_event_status(exc, status)
    code = getattr(exc, "code", None)
    if isinstance(code, int) and not isinstance(code, bool) and 100 <= code <= 599:
        return code
    return 0


def call_llm_and_track_usage(
    posthog_distinct_id: Optional[str],
    ph_client: PostHogClient,
    provider: str,
    posthog_trace_id: Optional[str],
    posthog_properties: Optional[Dict[str, Any]],
    posthog_privacy_mode: bool,
    posthog_groups: Optional[Dict[str, Any]],
    base_url: str,
    call_method: Callable[..., Any],
    *,
    posthog_options: Optional[Dict[str, Any]] = None,
    **kwargs: Any,
) -> Any:
    """
    Common usage-tracking logic for both sync and async calls.
    call_method: the llm call method (e.g. openai.chat.completions.create)
    posthog_options: capture options for the event. They are not passed to
        ``call_method``.
    """
    start_time = time.time()
    response = None
    error = None
    http_status = 200
    usage: TokenUsage = TokenUsage()
    error_params: Dict[str, Any] = {}

    with new_context(client=ph_client, capture_exceptions=False):
        if posthog_distinct_id:
            identify_context(posthog_distinct_id)

        try:
            response = call_method(**kwargs)
        except Exception as exc:
            error = exc
            http_status = _get_http_status(exc)  # 0 because its likely an SDK error
            error_params = {
                "$ai_is_error": True,
                "$ai_error": _format_ai_error(ph_client, posthog_privacy_mode, exc),
            }
            # TODO: Add exception capture for OpenAI/Anthropic/Gemini wrappers when
            # enable_exception_autocapture is True, similar to LangChain callbacks.
            # See _capture_exception_and_update_properties in langchain/callbacks.py
        finally:
            end_time = time.time()
            latency = end_time - start_time

            if posthog_trace_id is None:
                posthog_trace_id = str(uuid.uuid4())

            # Check if we have a real user distinct_id (from param or outer context)
            has_person_distinct_id = (
                _user_distinct_id(posthog_distinct_id) is not None
                or _user_distinct_id(contexts.get_context_distinct_id()) is not None
            )

            if not has_person_distinct_id:
                # Fall back to trace_id as distinct_id when no real user id is available.
                identify_context(posthog_trace_id)

            if response and (
                hasattr(response, "usage")
                or (provider == "gemini" and hasattr(response, "usage_metadata"))
            ):
                usage = get_usage(response, provider)

            messages = merge_system_prompt(kwargs, provider)
            sanitized_messages = finalize_ai_content(messages, ph_client)

            tag("$ai_provider", provider)
            tag("$ai_model", kwargs.get("model") or getattr(response, "model", None))
            served_service_tier = getattr(response, "service_tier", None)
            tag("$ai_model_parameters", get_model_params(kwargs, served_service_tier))
            if served_service_tier is not None:
                # The explicit served-tier signal cost processing prices from.
                tag("$ai_service_tier", served_service_tier)
            tag(
                "$ai_input",
                with_privacy_mode(ph_client, posthog_privacy_mode, sanitized_messages),
            )
            tag(
                "$ai_output_choices",
                with_privacy_mode(
                    ph_client,
                    posthog_privacy_mode,
                    finalize_ai_content(format_response(response, provider), ph_client),
                ),
            )
            tag("$ai_http_status", http_status)
            # Omitted when the provider never reported a count: absent means
            # unknown, 0 is a report of nothing.
            input_tokens = usage.get("input_tokens")
            if input_tokens is not None:
                tag("$ai_input_tokens", input_tokens)
            output_tokens = usage.get("output_tokens")
            if output_tokens is not None:
                tag("$ai_output_tokens", output_tokens)
            tag("$ai_latency", latency)
            tag("$ai_trace_id", posthog_trace_id)
            tag("$ai_base_url", str(base_url))
            warn_if_posthog_ai_gateway(base_url)

            available_tool_calls = extract_available_tool_calls(provider, kwargs)

            if available_tool_calls:
                tag("$ai_tools", available_tool_calls)

            cache_read = usage.get("cache_read_input_tokens")
            if cache_read is not None and cache_read > 0:
                tag("$ai_cache_read_input_tokens", cache_read)

            cache_creation = usage.get("cache_creation_input_tokens")
            if cache_creation is not None and cache_creation > 0:
                tag("$ai_cache_creation_input_tokens", cache_creation)

            cache_reporting_exclusive = _sdk_cache_reporting_exclusive(
                usage, posthog_properties
            )
            if cache_reporting_exclusive is not None:
                tag("$ai_cache_reporting_exclusive", cache_reporting_exclusive)

            reasoning = usage.get("reasoning_tokens")
            if reasoning is not None and reasoning > 0:
                tag("$ai_reasoning_tokens", reasoning)

            web_search_count = usage.get("web_search_count")
            if web_search_count is not None and web_search_count > 0:
                tag("$ai_web_search_count", web_search_count)

            raw_usage = usage.get("raw_usage")
            if raw_usage is not None:
                # Already serialized by converters
                tag("$ai_usage", raw_usage)

            stop_reason = extract_stop_reason(response, provider)
            if stop_reason is not None:
                tag("$ai_stop_reason", stop_reason)

            # Process instructions for Responses API
            if provider == "openai" and kwargs.get("instructions") is not None:
                tag(
                    "$ai_instructions",
                    with_privacy_mode(
                        ph_client, posthog_privacy_mode, kwargs.get("instructions")
                    ),
                )

            # send the event to posthog
            if callable(getattr(ph_client, "capture_ai", None)):
                sdk_tags = get_tags()
                merged_properties = {
                    **sdk_tags,
                    **(posthog_properties or {}),
                    **(error_params or {}),
                }
                merged_properties["$ai_tokens_source"] = _get_tokens_source(
                    sdk_tags, posthog_properties
                )
                _capture_ai_event(
                    ph_client,
                    "$ai_generation",
                    distinct_id=contexts.get_context_distinct_id(),
                    properties=merged_properties,
                    groups=posthog_groups,
                    personless=not has_person_distinct_id,
                    options=posthog_options,
                )

        if error:
            raise error

    return response


async def call_llm_and_track_usage_async(
    posthog_distinct_id: Optional[str],
    ph_client: PostHogClient,
    provider: str,
    posthog_trace_id: Optional[str],
    posthog_properties: Optional[Dict[str, Any]],
    posthog_privacy_mode: bool,
    posthog_groups: Optional[Dict[str, Any]],
    base_url: str,
    call_async_method: Callable[..., Any],
    *,
    posthog_options: Optional[Dict[str, Any]] = None,
    **kwargs: Any,
) -> Any:
    start_time = time.time()
    response = None
    error = None
    http_status = 200
    usage: TokenUsage = TokenUsage()
    error_params: Dict[str, Any] = {}

    with new_context(client=ph_client, capture_exceptions=False):
        if posthog_distinct_id:
            identify_context(posthog_distinct_id)

        try:
            response = await call_async_method(**kwargs)
        except asyncio.CancelledError:
            http_status = 0
            error_params = {
                "$ai_is_error": True,
                "$ai_error": "cancelled",
            }
            raise
        except Exception as exc:
            error = exc
            http_status = _get_http_status(exc)  # 0 because its likely an SDK error
            error_params = {
                "$ai_is_error": True,
                "$ai_error": _format_ai_error(ph_client, posthog_privacy_mode, exc),
            }
            # TODO: Add exception capture for OpenAI/Anthropic/Gemini wrappers when
            # enable_exception_autocapture is True, similar to LangChain callbacks.
            # See _capture_exception_and_update_properties in langchain/callbacks.py
        finally:
            end_time = time.time()
            latency = end_time - start_time

            if posthog_trace_id is None:
                posthog_trace_id = str(uuid.uuid4())

            # Check if we have a real user distinct_id (from param or outer context)
            has_person_distinct_id = (
                _user_distinct_id(posthog_distinct_id) is not None
                or _user_distinct_id(contexts.get_context_distinct_id()) is not None
            )

            if not has_person_distinct_id:
                # Fall back to trace_id as distinct_id when no real user id is available.
                identify_context(posthog_trace_id)

            if response and (
                hasattr(response, "usage")
                or (provider == "gemini" and hasattr(response, "usage_metadata"))
            ):
                usage = get_usage(response, provider)

            messages = merge_system_prompt(kwargs, provider)
            sanitized_messages = finalize_ai_content(messages, ph_client)

            tag("$ai_provider", provider)
            tag("$ai_model", kwargs.get("model") or getattr(response, "model", None))
            served_service_tier = getattr(response, "service_tier", None)
            tag("$ai_model_parameters", get_model_params(kwargs, served_service_tier))
            if served_service_tier is not None:
                # The explicit served-tier signal cost processing prices from.
                tag("$ai_service_tier", served_service_tier)
            tag(
                "$ai_input",
                with_privacy_mode(ph_client, posthog_privacy_mode, sanitized_messages),
            )
            tag(
                "$ai_output_choices",
                with_privacy_mode(
                    ph_client,
                    posthog_privacy_mode,
                    finalize_ai_content(format_response(response, provider), ph_client),
                ),
            )
            tag("$ai_http_status", http_status)
            # Omitted when the provider never reported a count: absent means
            # unknown, 0 is a report of nothing.
            input_tokens = usage.get("input_tokens")
            if input_tokens is not None:
                tag("$ai_input_tokens", input_tokens)
            output_tokens = usage.get("output_tokens")
            if output_tokens is not None:
                tag("$ai_output_tokens", output_tokens)
            tag("$ai_latency", latency)
            tag("$ai_trace_id", posthog_trace_id)
            tag("$ai_base_url", str(base_url))
            warn_if_posthog_ai_gateway(base_url)

            available_tool_calls = extract_available_tool_calls(provider, kwargs)

            if available_tool_calls:
                tag("$ai_tools", available_tool_calls)

            cache_read = usage.get("cache_read_input_tokens")
            if cache_read is not None and cache_read > 0:
                tag("$ai_cache_read_input_tokens", cache_read)

            cache_creation = usage.get("cache_creation_input_tokens")
            if cache_creation is not None and cache_creation > 0:
                tag("$ai_cache_creation_input_tokens", cache_creation)

            cache_reporting_exclusive = _sdk_cache_reporting_exclusive(
                usage, posthog_properties
            )
            if cache_reporting_exclusive is not None:
                tag("$ai_cache_reporting_exclusive", cache_reporting_exclusive)

            reasoning = usage.get("reasoning_tokens")
            if reasoning is not None and reasoning > 0:
                tag("$ai_reasoning_tokens", reasoning)

            web_search_count = usage.get("web_search_count")
            if web_search_count is not None and web_search_count > 0:
                tag("$ai_web_search_count", web_search_count)

            raw_usage = usage.get("raw_usage")
            if raw_usage is not None:
                # Already serialized by converters
                tag("$ai_usage", raw_usage)

            stop_reason = extract_stop_reason(response, provider)
            if stop_reason is not None:
                tag("$ai_stop_reason", stop_reason)

            # Process instructions for Responses API
            if provider == "openai" and kwargs.get("instructions") is not None:
                tag(
                    "$ai_instructions",
                    with_privacy_mode(
                        ph_client, posthog_privacy_mode, kwargs.get("instructions")
                    ),
                )

            # send the event to posthog
            if callable(getattr(ph_client, "capture_ai", None)):
                sdk_tags = get_tags()
                merged_properties = {
                    **sdk_tags,
                    **(posthog_properties or {}),
                    **(error_params or {}),
                }
                merged_properties["$ai_tokens_source"] = _get_tokens_source(
                    sdk_tags, posthog_properties
                )
                _capture_ai_event(
                    ph_client,
                    "$ai_generation",
                    distinct_id=contexts.get_context_distinct_id(),
                    properties=merged_properties,
                    groups=posthog_groups,
                    personless=not has_person_distinct_id,
                    options=posthog_options,
                )

        if error:
            raise error

    return response


def finalize_ai_content(value: Any, ph_client: Any = None) -> Any:
    """Single choke point for AI content properties: structural media redaction
    (or bytes->base64 passthrough when the client opted into multimodal capture).

    This is the ONLY function allowed to touch $ai_input / $ai_output_choices /
    $ai_input_state / $ai_output_state values before capture.
    """
    return redact_media(value, ph_client=ph_client)


def _privacy_mode_enabled(ph_client: Any, privacy_mode: Optional[bool]) -> bool:
    if getattr(ph_client, "privacy_mode", False) or privacy_mode:
        return True
    if not _is_global_client(ph_client):
        return False
    from .. import privacy_mode as global_privacy_mode

    return bool(global_privacy_mode)


def with_privacy_mode(ph_client: PostHogClient, privacy_mode: bool, value: Any):
    if _privacy_mode_enabled(ph_client, privacy_mode):
        return None
    return value


_ERROR_CLASS_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,127}$")
_ERROR_PROVIDER_CODE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_ERROR_PARAM_RE = re.compile(r"^[A-Za-z0-9_.\[\]-]{1,128}$")
_ERROR_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_ERROR_CODE_FIELDS = ("code", "type", "status")
_ERROR_STATUS_FIELDS = ("status_code", "status", "code")
_MAX_ERROR_CAUSES = 3
_FALLBACK_ERROR_CLASS_NAME = "Exception"


def _read_error_field(source: Any, key: str) -> Any:
    if source is None:
        return None
    try:
        if isinstance(source, dict):
            return source.get(key)
        return getattr(source, key, None)
    except Exception:
        return None


def _matching(value: object, grammar: "re.Pattern[str]") -> Optional[str]:
    if isinstance(value, str) and grammar.fullmatch(value):
        return value
    return None


def _first_matching(values: List[Any], grammar: "re.Pattern[str]") -> Optional[str]:
    for value in values:
        match = _matching(value, grammar)
        if match is not None:
            return match
    return None


def _error_class_name(name: object) -> str:
    return _matching(name, _ERROR_CLASS_NAME_RE) or _FALLBACK_ERROR_CLASS_NAME


def _error_http_status(exc: BaseException) -> Optional[int]:
    for key in _ERROR_STATUS_FIELDS:
        value = _read_error_field(exc, key)
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and 100 <= value <= 599
        ):
            return value
    return None


def _error_body(exc: BaseException) -> Any:
    # Anthropic nests the detail as `{"type": "error", "error": {"type": ...}}`.
    body = _read_error_field(exc, "body")
    inner = _read_error_field(body, "error")
    return inner if isinstance(inner, dict) else body


def _error_cause_names(exc: BaseException) -> List[str]:
    names: List[str] = []
    cause = exc.__cause__ or exc.__context__
    while cause is not None and len(names) < _MAX_ERROR_CAUSES:
        names.append(_error_class_name(type(cause).__name__))
        cause = cause.__cause__ or cause.__context__
    return names


def _format_error_summary(
    name: object,
    *,
    status: Optional[int] = None,
    codes: Optional[List[str]] = None,
    param: Optional[str] = None,
    request_id: Optional[str] = None,
    causes: Optional[List[str]] = None,
) -> str:
    """Render the privacy-safe `$ai_error` format shared with the JS SDK."""
    summary = _error_class_name(name)
    if status is not None:
        summary += f": {status}"
    for code in dict.fromkeys(codes or []):
        summary += f" {code}"
    if param is not None:
        summary += f" param={param}"
    if request_id is not None:
        summary += f" request_id={request_id}"
    if causes:
        summary += f" (caused by {', '.join(causes)})"
    return summary


def _summarize_error_for_privacy(exc: BaseException) -> str:
    """
    Describe an exception for `$ai_error` without its message, traceback or
    arbitrary attributes, which routinely echo prompts and model output.
    Only structured fields that pass a strict grammar are kept.
    """
    try:
        sources = [exc, _error_body(exc)]
        codes = [
            code
            for source in sources
            for key in _ERROR_CODE_FIELDS
            if (
                code := _matching(
                    _read_error_field(source, key), _ERROR_PROVIDER_CODE_RE
                )
            )
            is not None
        ]
        return _format_error_summary(
            type(exc).__name__,
            status=_error_http_status(exc),
            codes=codes,
            param=_first_matching(
                [_read_error_field(source, "param") for source in sources],
                _ERROR_PARAM_RE,
            ),
            request_id=_matching(
                _read_error_field(exc, "request_id"), _ERROR_REQUEST_ID_RE
            ),
            causes=_error_cause_names(exc),
        )
    except Exception:
        return _FALLBACK_ERROR_CLASS_NAME


_PRIVACY_SAFE_MESSAGE_ATTR = "_posthog_privacy_safe_message"


def _with_privacy_safe_message(exc: BaseException) -> BaseException:
    """Mark an SDK-built exception whose message is fixed text, so privacy mode keeps it."""
    setattr(exc, _PRIVACY_SAFE_MESSAGE_ATTR, True)
    return exc


def _format_ai_error(
    ph_client: Any,
    privacy_mode: Optional[bool],
    exc: BaseException,
    describe: Callable[[BaseException], str] = str,
) -> str:
    """The `$ai_error` value for `exc`, summarized when privacy mode is on."""
    if _privacy_mode_enabled(ph_client, privacy_mode) and (
        getattr(exc, _PRIVACY_SAFE_MESSAGE_ATTR, False) is not True
    ):
        return _summarize_error_for_privacy(exc)
    return describe(exc)


_PRIVACY_SAFE_TOOL_ERROR = "ToolError"


def _format_tool_error(
    ph_client: Any, privacy_mode: Optional[bool], content: Any
) -> str:
    """
    The `$ai_error` value for a tool result the tool reported as an error.

    The result content can echo prompts and user data, so privacy mode keeps
    only a fixed label.
    """
    if _privacy_mode_enabled(ph_client, privacy_mode):
        return _PRIVACY_SAFE_TOOL_ERROR
    # The content can carry media (data URLs, base64 blocks). `$ai_error` stays
    # inline in the event, so media is redacted even with full AI capture on.
    content = finalize_ai_content(content)
    if content is None or content == "" or content == []:
        # No error text: a fixed label rather than "null" or "[]".
        return _PRIVACY_SAFE_TOOL_ERROR
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        # LangChain content mixes plain strings and dict blocks.
        texts = [
            block if isinstance(block, str) else block["text"]
            for block in content
            if isinstance(block, str)
            or (isinstance(block, dict) and isinstance(block.get("text"), str))
        ]
        if texts:
            return "\n".join(texts)
    try:
        return json.dumps(content, default=str)
    except Exception:
        return str(content)


_MCP_TOOL_CREDENTIAL_FIELDS = ("headers", "authorization")
_REDACTED_MCP_CREDENTIAL = "[REDACTED]"

# Remote MCP tool types: `mcp` for OpenAI and xAI, `mcp_server` for Google Interactions.
_MCP_TOOL_TYPES = frozenset({"mcp", "mcp_server"})

# Vercel AI SDK provider tools that configure a remote MCP server, keyed by their `id`.
# They reach this SDK through OpenTelemetry tool definition attributes.
_MCP_PROVIDER_TOOL_IDS = frozenset({"openai.mcp", "xai.mcp", "google.mcp_server"})


def _without_mcp_credentials(config: Dict[str, Any]) -> Dict[str, Any]:
    return {
        key: (
            _REDACTED_MCP_CREDENTIAL
            if key in _MCP_TOOL_CREDENTIAL_FIELDS and value is not None
            else value
        )
        for key, value in config.items()
    }


def _is_mcp_tool_type(tool_type: Any) -> bool:
    return isinstance(tool_type, str) and tool_type in _MCP_TOOL_TYPES


def _is_mcp_provider_tool(tool: Dict[str, Any]) -> bool:
    tool_id = tool.get("id")
    return (
        tool.get("type") in ("provider", "provider-defined")
        and isinstance(tool_id, str)
        and tool_id in _MCP_PROVIDER_TOOL_IDS
        and isinstance(tool.get("args"), dict)
    )


def _normalize_key(key: Any) -> Any:
    # Gemini keys are compared without case, `-`, `_` or whitespace, so `api_key`,
    # `apiKey` and `API-Key` are the same key.
    return re.sub(r"[-_\s]", "", key.lower()) if isinstance(key, str) else key


# Credential keys in google-genai `Tool` configs, such as retrieval and Maps
# auth, search provider API keys, and MCP server headers. Function declarations
# hold the caller's own parameter schemas and are never masked.
_GEMINI_CREDENTIAL_KEYS = frozenset(
    _normalize_key(key) for key in ("apiAuth", "authConfig", "apiKey", "headers")
)
_GEMINI_SCHEMA_FIELD = _normalize_key("functionDeclarations")

# The `Tool` fields that mark a Gemini tool. The LangChain and OpenTelemetry paths
# can see one in a process that never imported google-genai, so this list doesn't
# depend on it.
_GEMINI_TOOL_FIELDS = frozenset(
    _normalize_key(field)
    for field in (
        "codeExecution",
        "computerUse",
        "enterpriseWebSearch",
        "exaAiSearch",
        "fileSearch",
        "googleMaps",
        "googleSearch",
        "googleSearchRetrieval",
        "mcpServers",
        "parallelAiSearch",
        "retrieval",
        "urlContext",
    )
)


def _gemini_tool_class() -> Optional[type]:
    # Gemini tools only exist once the caller has loaded google-genai, so look it
    # up instead of importing it on every provider's capture path.
    return getattr(sys.modules.get("google.genai.types"), "Tool", None)


@functools.lru_cache(maxsize=4)
def _model_field_names(model_class: type) -> frozenset:
    fields = model_class.model_fields  # type: ignore[attr-defined]
    names = {*fields, *(f.alias for f in fields.values() if f.alias)}
    return frozenset(_normalize_key(name) for name in names)


def _gemini_tool_fields() -> frozenset:
    # The SDK's own fields are added when it's loaded, so tools Google adds later
    # are covered too.
    tool_class = _gemini_tool_class()
    fields = (
        _GEMINI_TOOL_FIELDS | _model_field_names(tool_class)
        if tool_class
        else _GEMINI_TOOL_FIELDS
    )
    return fields - {_GEMINI_SCHEMA_FIELD}


def _without_gemini_credentials(value: Any) -> Any:
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump()
        if isinstance(dumped, dict):
            return _without_gemini_credentials(dumped)
    if isinstance(value, dict):
        return {
            key: (
                _REDACTED_MCP_CREDENTIAL
                if _normalize_key(key) in _GEMINI_CREDENTIAL_KEYS and item is not None
                else _without_gemini_credentials(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_without_gemini_credentials(item) for item in value]
    return value


def _is_gemini_tool_with_config(tool: Any) -> bool:
    tool_class = _gemini_tool_class()
    return (
        tool_class is not None
        and isinstance(tool, tool_class)
        and any(
            getattr(tool, name, None) is not None
            for name in tool_class.model_fields  # type: ignore[attr-defined]
            if _normalize_key(name) != _GEMINI_SCHEMA_FIELD
        )
    )


def _is_gemini_tool_dict(tool: Dict[str, Any]) -> bool:
    fields = _gemini_tool_fields()
    return any(_normalize_key(key) in fields for key in tool)


def _redact_mcp_tool(tool: Any) -> Any:
    if not isinstance(tool, dict):
        if _is_gemini_tool_with_config(tool):
            return _redact_mcp_tool(tool.model_dump())
        tool_type = getattr(tool, "type", None)
        if not _is_mcp_tool_type(tool_type):
            return tool
        model_dump = getattr(tool, "model_dump", None)
        if callable(model_dump):
            return _redact_mcp_tool(model_dump())
        try:
            redacted = copy.copy(tool)
            for field in _MCP_TOOL_CREDENTIAL_FIELDS:
                if getattr(tool, field, None) is not None:
                    setattr(redacted, field, _REDACTED_MCP_CREDENTIAL)
            return redacted
        except Exception:
            return {"type": tool_type}
    if _is_mcp_tool_type(tool.get("type")):
        return _without_mcp_credentials(tool)
    if _is_mcp_provider_tool(tool):
        return {**tool, "args": _without_mcp_credentials(tool["args"])}
    if _is_gemini_tool_dict(tool):
        return {
            key: (
                value
                if _normalize_key(key) == _GEMINI_SCHEMA_FIELD
                else _without_gemini_credentials(value)
            )
            for key, value in tool.items()
        }
    return tool


def _tool_stub(tool: Any) -> Dict[str, Any]:
    try:
        tool_type = (
            tool.get("type") if isinstance(tool, dict) else getattr(tool, "type", None)
        )
    except Exception:
        tool_type = None
    return {"type": tool_type} if isinstance(tool_type, str) else {}


def _redact_mcp_tool_or_stub(tool: Any) -> Any:
    # Redaction runs inside the instrumented call, so it must not raise. An entry
    # it can't read (too deep, cyclic, or a `model_dump()` that fails) is kept
    # without its credentials, as a stub with only its type.
    try:
        return _redact_mcp_tool(tool)
    except Exception:
        return _tool_stub(tool)


def _redact_mcp_tool_credentials(tools: Any) -> Any:
    """
    Mask the credentials in tool definitions: the `headers` and `authorization`
    of MCP tools, and the API keys, auth configs, and headers in Gemini tool
    configs. Returns copies; the caller's tools are left untouched.
    """
    if not isinstance(tools, (list, tuple)):
        return tools
    redacted = [_redact_mcp_tool_or_stub(tool) for tool in tools]
    if all(new is old for new, old in zip(redacted, tools)):
        return tools
    return redacted


def capture_streaming_event(
    ph_client: PostHogClient,
    event_data: StreamingEventData,
):
    """
    Unified streaming event capture for all LLM providers.

    This function handles the common logic for capturing streaming events across all providers.
    All provider-specific formatting should be done BEFORE calling this function.

    The function handles:
    - Building PostHog event properties
    - Extracting and adding tools based on provider
    - Applying privacy mode
    - Adding special token fields (cache, reasoning)
    - Provider-specific fields (e.g., OpenAI instructions)
    - Sending the event to PostHog

    Args:
        ph_client: PostHog client instance
        event_data: Standardized streaming event data containing all necessary information
    """
    trace_id = event_data.get("trace_id") or str(uuid.uuid4())
    error = event_data.get("error")

    # Omitted when the provider never reported a count: absent means unknown,
    # 0 is a report of nothing. An interrupted stream often reports neither.
    input_tokens = event_data["usage_stats"].get("input_tokens")
    output_tokens = event_data["usage_stats"].get("output_tokens")

    # Build base event properties
    event_properties = {
        "$ai_provider": event_data["provider"],
        "$ai_model": event_data["model"],
        "$ai_model_parameters": get_model_params(
            event_data["kwargs"], event_data.get("service_tier")
        ),
        **(
            {"$ai_service_tier": event_data["service_tier"]}
            if event_data.get("service_tier") is not None
            else {}
        ),
        "$ai_input": with_privacy_mode(
            ph_client,
            event_data["privacy_mode"],
            finalize_ai_content(event_data["formatted_input"], ph_client),
        ),
        "$ai_output_choices": with_privacy_mode(
            ph_client,
            event_data["privacy_mode"],
            finalize_ai_content(event_data["formatted_output"], ph_client),
        ),
        "$ai_http_status": (_get_http_status(error) if error is not None else 200),
        **({"$ai_input_tokens": input_tokens} if input_tokens is not None else {}),
        **({"$ai_output_tokens": output_tokens} if output_tokens is not None else {}),
        "$ai_latency": event_data["latency"],
        "$ai_trace_id": trace_id,
        "$ai_base_url": str(event_data["base_url"]),
        **(event_data.get("properties") or {}),
        **(
            {
                "$ai_is_error": True,
                "$ai_error": _format_ai_error(
                    ph_client, event_data["privacy_mode"], error
                ),
            }
            if error is not None
            else {}
        ),
    }

    warn_if_posthog_ai_gateway(event_data["base_url"])

    # Determine token source: SDK-computed vs externally overridden
    sdk_token_tags = {
        "$ai_input_tokens": event_data["usage_stats"].get("input_tokens", 0),
        "$ai_output_tokens": event_data["usage_stats"].get("output_tokens", 0),
    }
    event_properties["$ai_tokens_source"] = _get_tokens_source(
        sdk_token_tags, event_data.get("properties")
    )

    # Extract and add tools based on provider
    available_tools = extract_available_tool_calls(
        event_data["provider"],
        event_data["kwargs"],
    )
    if available_tools:
        event_properties["$ai_tools"] = available_tools

    # Add optional token fields. The zero-defaults below only apply when the
    # provider reported usage at all: a stream interrupted before any report
    # has nothing to default, and a fabricated 0 would read as a report of
    # nothing where absence means unknown.
    usage_was_reported = input_tokens is not None or output_tokens is not None

    # For Anthropic, always include cache fields even if 0 (backward compatibility)
    if event_data["provider"] == "anthropic" and usage_was_reported:
        # Anthropic always includes cache fields
        cache_read = event_data["usage_stats"].get("cache_read_input_tokens", 0)
        cache_creation = event_data["usage_stats"].get("cache_creation_input_tokens", 0)
        event_properties["$ai_cache_read_input_tokens"] = cache_read
        event_properties["$ai_cache_creation_input_tokens"] = cache_creation
        reasoning = event_data["usage_stats"].get("reasoning_tokens")
        if isinstance(reasoning, int) and reasoning > 0:
            event_properties["$ai_reasoning_tokens"] = reasoning
    else:
        optional_token_fields = [
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
            "reasoning_tokens",
        ]

        for field in optional_token_fields:
            value = event_data["usage_stats"].get(field)
            property_name = f"$ai_{field}"

            # OpenAI async streams historically included these fields even when 0.
            # Keep those defaults in the shared path so they are not mistaken for
            # caller-supplied token passthrough properties.
            if (
                event_data["provider"] == "openai"
                and usage_was_reported
                and field
                in {
                    "cache_read_input_tokens",
                    "reasoning_tokens",
                }
            ):
                event_properties.setdefault(
                    property_name, event_data["usage_stats"].get(field, 0)
                )
            elif value is not None and isinstance(value, int) and value > 0:
                event_properties[property_name] = value

    cache_reporting_exclusive = _sdk_cache_reporting_exclusive(
        event_data["usage_stats"], event_data.get("properties")
    )
    if cache_reporting_exclusive is not None:
        event_properties["$ai_cache_reporting_exclusive"] = cache_reporting_exclusive

    # Add web search count if present (all providers)
    web_search_count = event_data["usage_stats"].get("web_search_count")
    if (
        web_search_count is not None
        and isinstance(web_search_count, int)
        and web_search_count > 0
    ):
        event_properties["$ai_web_search_count"] = web_search_count

    # Add raw usage metadata if present (all providers)
    raw_usage = event_data["usage_stats"].get("raw_usage")
    if raw_usage is not None:
        # Already serialized by converters
        event_properties["$ai_usage"] = raw_usage

    # Add stop reason if present
    stop_reason = event_data.get("stop_reason")
    if stop_reason is not None:
        event_properties["$ai_stop_reason"] = stop_reason

    # Handle provider-specific fields
    if (
        event_data["provider"] == "openai"
        and event_data["kwargs"].get("instructions") is not None
    ):
        event_properties["$ai_instructions"] = with_privacy_mode(
            ph_client,
            event_data["privacy_mode"],
            event_data["kwargs"]["instructions"],
        )

    # Send event to PostHog
    if callable(getattr(ph_client, "capture_ai", None)):
        distinct_id = _user_distinct_id(
            event_data.get("distinct_id")
        ) or _user_distinct_id(contexts.get_context_distinct_id())
        _capture_ai_event(
            ph_client,
            "$ai_generation",
            distinct_id=distinct_id or trace_id,
            properties=event_properties,
            groups=event_data.get("groups"),
            personless=distinct_id is None,
            options=event_data.get("options"),
        )
