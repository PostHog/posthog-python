import os
import uuid
from typing import Any, Dict, Optional

try:
    from google import genai
except ImportError:
    raise ModuleNotFoundError(
        "Please install the Google Gemini SDK to use this feature: 'pip install google-genai'"
    )

from ...client import Client as PostHogClient
from ..types import StreamingEventData, TokenUsage
from ..utils import (
    _ai_event_options,
    _capture_ai_event,
    _resolve_ai_client,
    _resolve_distinct_id,
    capture_streaming_event,
    finalize_ai_content,
    _format_ai_error,
    _get_http_status,
    merge_system_prompt,
    with_privacy_mode,
)
from .gemini_converter import (
    extract_gemini_embedding_token_count,
    format_gemini_streaming_output,
)

_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"


def _build_gemini_client_args(
    *,
    api_key: Optional[str],
    vertexai: Optional[bool],
    credentials: Optional[Any],
    project: Optional[str],
    location: Optional[str],
    debug_config: Optional[Any],
    http_options: Optional[Any],
) -> Dict[str, Any]:
    """Build provider client arguments while preserving Gemini auth precedence."""
    client_args: Dict[str, Any] = {}

    optional_args = {
        "vertexai": vertexai,
        "credentials": credentials,
        "project": project,
        "location": location,
        "debug_config": debug_config,
        "http_options": http_options,
    }
    client_args.update(
        {name: value for name, value in optional_args.items() if value is not None}
    )

    if vertexai:
        if api_key is not None:
            client_args["api_key"] = api_key
        return client_args

    resolved_api_key = api_key
    if resolved_api_key is None:
        resolved_api_key = (
            os.environ.get("GOOGLE_API_KEY")
            or os.environ.get("GEMINI_API_KEY")
            or os.environ.get("API_KEY")
        )
    # The provider can select Vertex AI from the environment without an API
    # key. Let it validate credentials instead of rejecting that configuration.
    if resolved_api_key is not None:
        client_args["api_key"] = resolved_api_key
    return client_args


def _build_gemini_client(
    *,
    api_key: Optional[str],
    vertexai: Optional[bool],
    credentials: Optional[Any],
    project: Optional[str],
    location: Optional[str],
    debug_config: Optional[Any],
    http_options: Optional[Any],
) -> Any:
    """Construct the provider client shared by every surface of one adapter."""
    return genai.Client(
        **_build_gemini_client_args(
            api_key=api_key,
            vertexai=vertexai,
            credentials=credentials,
            project=project,
            location=location,
            debug_config=debug_config,
            http_options=http_options,
        )
    )


class _GeminiAioNamespace:
    """
    Mirrors ``genai.Client().aio``: the async surface of a single client.

    Pairs the tracked async ``models`` adapter with the provider's async
    ``files`` API so ``client.aio.models`` and ``client.aio.files`` resolve the
    same way they do on the real SDK.
    """

    def __init__(self, models: Any, files: Any):
        self.models = models
        self.files = files


class _GeminiModelsPolicy:
    """Shared telemetry policy for the explicit sync and async Gemini adapters."""

    _ph_client: PostHogClient

    def _initialize_policy(
        self,
        *,
        api_key: Optional[str],
        vertexai: Optional[bool],
        credentials: Optional[Any],
        project: Optional[str],
        location: Optional[str],
        debug_config: Optional[Any],
        http_options: Optional[Any],
        posthog_client: Optional[PostHogClient],
        posthog_distinct_id: Optional[str],
        posthog_properties: Optional[Dict[str, Any]],
        posthog_privacy_mode: bool,
        posthog_groups: Optional[Dict[str, Any]],
        posthog_options: Optional[Dict[str, Any]] = None,
        provider_client: Optional[Any] = None,
    ) -> None:
        self._ph_client = _resolve_ai_client(posthog_client)
        self._default_distinct_id = posthog_distinct_id
        self._default_properties = posthog_properties or {}
        self._default_privacy_mode = posthog_privacy_mode
        self._default_groups = posthog_groups
        self._default_options = _ai_event_options(posthog_options)

        # Every surface of one PostHog client (sync models, aio models, files)
        # shares a single provider client rather than opening its own.
        self._client = (
            provider_client
            if provider_client is not None
            else _build_gemini_client(
                api_key=api_key,
                vertexai=vertexai,
                credentials=credentials,
                project=project,
                location=location,
                debug_config=debug_config,
                http_options=http_options,
            )
        )
        self._base_url = _GEMINI_BASE_URL

    def _merge_posthog_params(
        self,
        call_distinct_id: Optional[str],
        call_trace_id: Optional[str],
        call_properties: Optional[Dict[str, Any]],
        call_privacy_mode: Optional[bool],
        call_groups: Optional[Dict[str, Any]],
    ):
        """Merge call-level PostHog parameters with client defaults."""
        distinct_id = (
            call_distinct_id
            if call_distinct_id is not None
            else self._default_distinct_id
        )
        # A call can add redaction but never lift the client default.
        privacy_mode = self._default_privacy_mode or call_privacy_mode is True
        groups = call_groups if call_groups is not None else self._default_groups

        properties = dict(self._default_properties)
        if call_properties:
            properties.update(call_properties)

        trace_id = call_trace_id if call_trace_id is not None else str(uuid.uuid4())
        return distinct_id, trace_id, properties, privacy_mode, groups

    def _merge_posthog_options(
        self, call_options: Optional[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Merge call-level capture options over the client defaults, key by key."""
        return {**self._default_options, **_ai_event_options(call_options)}

    def _capture_streaming_event(
        self,
        model: str,
        contents,
        distinct_id: Optional[str],
        trace_id: Optional[str],
        properties: Optional[Dict[str, Any]],
        privacy_mode: bool,
        groups: Optional[Dict[str, Any]],
        kwargs: Dict[str, Any],
        usage_stats: TokenUsage,
        latency: float,
        output: Any,
        stop_reason: Optional[str] = None,
        error: Optional[BaseException] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> None:
        formatted_input = merge_system_prompt(
            {"contents": contents, **kwargs}, "gemini"
        )
        event_data = StreamingEventData(
            provider="gemini",
            model=model,
            base_url=self._base_url,
            kwargs=kwargs,
            formatted_input=formatted_input,
            formatted_output=format_gemini_streaming_output(output),
            usage_stats=usage_stats,
            latency=latency,
            distinct_id=distinct_id,
            trace_id=trace_id,
            properties=properties,
            privacy_mode=privacy_mode,
            groups=groups,
            stop_reason=stop_reason,
            error=error,
            options=options,
        )
        capture_streaming_event(self._ph_client, event_data)

    def _capture_embedding_outcome(
        self,
        *,
        model: str,
        contents: Any,
        distinct_id: Optional[str],
        trace_id: str,
        properties: Optional[Dict[str, Any]],
        privacy_mode: bool,
        groups: Optional[Dict[str, Any]],
        response: Any,
        error: Optional[Exception],
        latency: float,
        options: Optional[Dict[str, Any]] = None,
    ) -> None:
        input_tokens = (
            extract_gemini_embedding_token_count(response) if response else None
        )
        event_properties = {
            "$ai_provider": "gemini",
            "$ai_model": model,
            "$ai_input": with_privacy_mode(
                self._ph_client,
                privacy_mode,
                finalize_ai_content(contents, self._ph_client),
            ),
            "$ai_http_status": (_get_http_status(error) if error is not None else 200),
            # Omitted when the provider never reported a count: absent means
            # unknown, 0 is a report of nothing.
            **({"$ai_input_tokens": input_tokens} if input_tokens is not None else {}),
            "$ai_latency": latency,
            "$ai_trace_id": trace_id,
            "$ai_base_url": self._base_url,
            **(properties or {}),
        }

        if error:
            event_properties["$ai_is_error"] = True
            event_properties["$ai_error"] = _format_ai_error(
                self._ph_client, privacy_mode, error
            )

        resolved_distinct_id = _resolve_distinct_id(distinct_id)
        _capture_ai_event(
            self._ph_client,
            "$ai_embedding",
            distinct_id=(
                resolved_distinct_id if resolved_distinct_id is not None else trace_id
            ),
            properties=event_properties,
            groups=groups,
            personless=resolved_distinct_id is None,
            options=options,
        )
