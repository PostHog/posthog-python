import base64
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from posthog.test.ai.utils import POSTHOG_OPTIONS_CASES, assert_captured_options

try:
    from agents.tracing.span_data import (
        AgentSpanData,
        CustomSpanData,
        FunctionSpanData,
        GenerationSpanData,
        GuardrailSpanData,
        HandoffSpanData,
        ResponseSpanData,
        SpeechSpanData,
        TranscriptionSpanData,
    )

    from posthog.ai.openai_agents import PostHogTracingProcessor, instrument
    from posthog.ai.openai_agents.processor import _ensure_serializable

    OPENAI_AGENTS_AVAILABLE = True
except ImportError:
    OPENAI_AGENTS_AVAILABLE = False


# Skip all tests if OpenAI Agents SDK is not available
pytestmark = pytest.mark.skipif(
    not OPENAI_AGENTS_AVAILABLE, reason="OpenAI Agents SDK is not available"
)


@pytest.fixture(scope="function")
def mock_client():
    client = MagicMock()
    client.privacy_mode = False
    logging.getLogger("posthog").setLevel(logging.DEBUG)
    return client


@pytest.fixture(scope="function")
def processor(mock_client):
    return PostHogTracingProcessor(
        client=mock_client,
        distinct_id="test-user",
        privacy_mode=False,
    )


@pytest.fixture
def mock_trace():
    trace = MagicMock()
    trace.trace_id = "trace_123456789"
    trace.name = "Test Workflow"
    trace.group_id = "group_123"
    trace.metadata = {"key": "value"}
    return trace


@pytest.fixture
def mock_span():
    span = MagicMock()
    span.trace_id = "trace_123456789"
    span.span_id = "span_987654321"
    span.parent_id = None
    span.started_at = "2024-01-01T00:00:00Z"
    span.ended_at = "2024-01-01T00:00:01Z"
    span.error = None
    return span


class TestPostHogTracingProcessor:
    """Tests for the PostHogTracingProcessor class."""

    def test_initialization(self, mock_client):
        """Test processor initializes correctly."""
        processor = PostHogTracingProcessor(
            client=mock_client,
            distinct_id="user@example.com",
            privacy_mode=True,
            groups={"company": "acme"},
            properties={"env": "test"},
        )

        assert processor._client == mock_client
        assert processor._distinct_id == "user@example.com"
        assert processor._privacy_mode is True
        assert processor._groups == {"company": "acme"}
        assert processor._properties == {"env": "test"}

    def test_initialization_with_callable_distinct_id(self, mock_client, mock_trace):
        """Test processor with callable distinct_id resolver."""

        def resolver(trace):
            return trace.metadata.get("user_id", "default")

        processor = PostHogTracingProcessor(
            client=mock_client,
            distinct_id=resolver,
        )

        mock_trace.metadata = {"user_id": "resolved-user"}
        distinct_id = processor._get_distinct_id(mock_trace)
        assert distinct_id == "resolved-user"

    def test_on_trace_start_stores_metadata(self, processor, mock_client, mock_trace):
        """Test that on_trace_start stores metadata but does not capture an event."""
        processor.on_trace_start(mock_trace)

        mock_client.capture_ai.assert_not_called()
        assert mock_trace.trace_id in processor._trace_metadata

    def test_on_trace_end_captures_ai_trace(self, processor, mock_client, mock_trace):
        """Test that on_trace_end captures $ai_trace event."""
        processor.on_trace_start(mock_trace)
        processor.on_trace_end(mock_trace)

        mock_client.capture_ai.assert_called_once()
        call_kwargs = mock_client.capture_ai.call_args[1]

        assert call_kwargs["event"] == "$ai_trace"
        assert call_kwargs["distinct_id"] == "test-user"
        assert call_kwargs["properties"]["$ai_trace_id"] == "trace_123456789"
        assert call_kwargs["properties"]["$ai_trace_name"] == "Test Workflow"
        assert call_kwargs["properties"]["$ai_provider"] == "openai"
        assert call_kwargs["properties"]["$ai_framework"] == "openai-agents"
        assert "$ai_latency" in call_kwargs["properties"]

    def test_group_id_becomes_session_id(
        self, processor, mock_client, mock_trace, mock_span
    ):
        """Test that group_id lands on trace and span events as both session and group id."""
        processor.on_trace_start(mock_trace)

        mock_span.span_data = GenerationSpanData(model="gpt-4o")
        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)
        span_kwargs = mock_client.capture_ai.call_args[1]

        processor.on_trace_end(mock_trace)
        trace_kwargs = mock_client.capture_ai.call_args[1]

        assert span_kwargs["properties"]["$ai_session_id"] == "group_123"
        assert span_kwargs["properties"]["$ai_group_id"] == "group_123"
        assert trace_kwargs["properties"]["$ai_session_id"] == "group_123"
        assert trace_kwargs["properties"]["$ai_group_id"] == "group_123"

    @pytest.mark.parametrize(
        "distinct_id", [None, "", "  "], ids=["missing", "empty", "blank"]
    )
    def test_personless_mode_when_no_distinct_id(
        self, mock_client, mock_trace, distinct_id
    ):
        """Test that trace events use personless mode when no distinct_id is provided."""
        processor = PostHogTracingProcessor(
            client=mock_client,
            distinct_id=distinct_id,
        )

        processor.on_trace_start(mock_trace)
        processor.on_trace_end(mock_trace)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["options"] == {"process_person_profile": False}
        # Should fallback to trace_id as the distinct_id
        assert call_kwargs["distinct_id"] == mock_trace.trace_id

    def test_personless_mode_for_spans_when_no_distinct_id(
        self, mock_client, mock_trace, mock_span
    ):
        """Test that span events use personless mode when no distinct_id is provided."""
        processor = PostHogTracingProcessor(
            client=mock_client,
        )

        processor.on_trace_start(mock_trace)
        mock_client.capture_ai.reset_mock()

        span_data = GenerationSpanData(model="gpt-4o")
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["options"] == {"process_person_profile": False}
        assert call_kwargs["distinct_id"] == mock_span.trace_id

    def test_personless_mode_when_callable_returns_none(
        self, mock_client, mock_trace, mock_span
    ):
        """Test personless mode when callable distinct_id returns None."""

        def resolver(trace):
            return None  # Simulate no user ID available

        processor = PostHogTracingProcessor(
            client=mock_client,
            distinct_id=resolver,
        )

        processor.on_trace_start(mock_trace)
        mock_client.capture_ai.reset_mock()

        span_data = GenerationSpanData(model="gpt-4o")
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["options"] == {"process_person_profile": False}
        assert call_kwargs["distinct_id"] == mock_span.trace_id

    def test_person_profile_when_distinct_id_provided(self, mock_client, mock_trace):
        """Test that events create person profiles when distinct_id is provided."""
        processor = PostHogTracingProcessor(
            client=mock_client,
            distinct_id="real-user",
        )

        processor.on_trace_start(mock_trace)
        processor.on_trace_end(mock_trace)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert "options" not in call_kwargs

    def test_on_trace_end_clears_metadata(self, processor, mock_client, mock_trace):
        """Test that on_trace_end clears stored trace metadata."""
        processor.on_trace_start(mock_trace)
        assert mock_trace.trace_id in processor._trace_metadata

        processor.on_trace_end(mock_trace)
        assert mock_trace.trace_id not in processor._trace_metadata
        # Also verify it captured the event
        mock_client.capture_ai.assert_called_once()

    def test_on_span_start_tracks_time(self, processor, mock_span):
        """Test that on_span_start records start time."""
        processor.on_span_start(mock_span)
        assert mock_span.span_id in processor._span_start_times

    def test_generation_span_mapping(self, processor, mock_client, mock_span):
        """Test GenerationSpanData maps to $ai_generation event."""
        span_data = GenerationSpanData(
            input=[{"role": "user", "content": "Hello"}],
            output=[{"role": "assistant", "content": "Hi there!"}],
            model="gpt-4o",
            model_config={"temperature": 0.7, "max_tokens": 100},
            usage={"input_tokens": 10, "output_tokens": 20},
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        mock_client.capture_ai.assert_called_once()
        call_kwargs = mock_client.capture_ai.call_args[1]

        assert call_kwargs["event"] == "$ai_generation"
        assert call_kwargs["properties"]["$ai_trace_id"] == "trace_123456789"
        assert call_kwargs["properties"]["$ai_span_id"] == "span_987654321"
        assert call_kwargs["properties"]["$ai_provider"] == "openai"
        assert call_kwargs["properties"]["$ai_framework"] == "openai-agents"
        assert call_kwargs["properties"]["$ai_model"] == "gpt-4o"
        assert call_kwargs["properties"]["$ai_input_tokens"] == 10
        assert call_kwargs["properties"]["$ai_output_tokens"] == 20
        assert call_kwargs["properties"]["$ai_input"] == [
            {"role": "user", "content": "Hello"}
        ]
        assert call_kwargs["properties"]["$ai_output_choices"] == [
            {"role": "assistant", "content": "Hi there!"}
        ]

    def test_generation_span_with_reasoning_tokens(
        self, processor, mock_client, mock_span
    ):
        """Test GenerationSpanData includes reasoning tokens when present."""
        span_data = GenerationSpanData(
            model="o1-preview",
            usage={
                "input_tokens": 100,
                "output_tokens": 500,
                "reasoning_tokens": 400,
            },
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["properties"]["$ai_reasoning_tokens"] == 400

    def test_generation_span_reads_nested_cache_tokens(
        self, processor, mock_client, mock_span
    ):
        """The Agents SDK nests cached and reasoning tokens under the usage
        details fields of generation span usage."""
        from agents.usage import Usage, model_usage_to_span_usage
        from openai.types.responses.response_usage import (
            InputTokensDetails,
            OutputTokensDetails,
        )

        usage = Usage(
            requests=1,
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
            input_tokens_details=InputTokensDetails(
                cached_tokens=60, cache_write_tokens=0
            ),
            output_tokens_details=OutputTokensDetails(reasoning_tokens=40),
        )
        mock_span.span_data = GenerationSpanData(
            model="gpt-5-mini", usage=model_usage_to_span_usage(usage)
        )

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        props = mock_client.capture_ai.call_args[1]["properties"]
        assert props["$ai_input_tokens"] == 100
        assert props["$ai_cache_read_input_tokens"] == 60
        assert props["$ai_output_tokens"] == 50
        # Inclusive in output_tokens; forwarding it would be counted twice.
        assert "$ai_reasoning_tokens" not in props
        assert props["$ai_cache_reporting_exclusive"] is False

    def test_response_span_reads_cache_tokens(self, processor, mock_client, mock_span):
        """Response spans carry the OpenAI Responses usage object, with cached
        and reasoning tokens in its details fields."""
        from openai.types.responses import Response

        response = Response.model_validate(
            {
                "id": "resp_123",
                "object": "response",
                "created_at": 0,
                "model": "gpt-5-mini",
                "status": "completed",
                "parallel_tool_calls": True,
                "tool_choice": "auto",
                "tools": [],
                "output": [],
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "total_tokens": 150,
                    "input_tokens_details": {
                        "cached_tokens": 60,
                        "cache_write_tokens": 0,
                    },
                    "output_tokens_details": {"reasoning_tokens": 40},
                },
            }
        )
        mock_span.span_data = ResponseSpanData(response=response, input="Hi")

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        props = mock_client.capture_ai.call_args[1]["properties"]
        assert props["$ai_input_tokens"] == 100
        assert props["$ai_cache_read_input_tokens"] == 60
        assert props["$ai_output_tokens"] == 50
        # Inclusive in output_tokens; forwarding it would be counted twice.
        assert "$ai_reasoning_tokens" not in props
        assert props["$ai_cache_reporting_exclusive"] is False

    def test_response_span_reads_span_usage_without_response(
        self, processor, mock_client, mock_span
    ):
        """With trace_include_sensitive_data=False the Agents SDK leaves
        span_data.response unset but still records the token usage on
        span_data.usage."""
        mock_span.span_data = ResponseSpanData(
            usage={
                "requests": 1,
                "input_tokens": 100,
                "output_tokens": 50,
                "total_tokens": 150,
                "input_tokens_details": {
                    "cached_tokens": 60,
                    "cache_write_tokens": 0,
                },
                "output_tokens_details": {"reasoning_tokens": 40},
            }
        )

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        props = mock_client.capture_ai.call_args[1]["properties"]
        assert props["$ai_input_tokens"] == 100
        assert props["$ai_output_tokens"] == 50
        assert props["$ai_total_tokens"] == 150
        assert props["$ai_cache_read_input_tokens"] == 60
        assert props["$ai_cache_reporting_exclusive"] is False

    def test_cached_compatible_claude_usage_is_declared_inclusive(self):
        """A Claude model behind an OpenAI-compatible endpoint reports inclusive
        cached tokens. Without an explicit convention, the cost backend infers
        exclusive reporting from the model name and overcounts input cost."""
        from agents import set_trace_processors
        from agents.tracing import generation_span, trace

        client = MagicMock(privacy_mode=False, enable_full_ai_capture=False)
        set_trace_processors([])
        processor = instrument(client, distinct_id="review-user")
        try:
            with trace("compatible-model"):
                with generation_span(
                    model="anthropic/claude-sonnet-4.6",
                    usage={
                        "input_tokens": 10339,
                        "output_tokens": 60,
                        "input_tokens_details": {"cached_tokens": 10318},
                    },
                ):
                    pass
            properties = next(
                call.kwargs["properties"]
                for call in client.capture_ai.call_args_list
                if call.kwargs["event"] == "$ai_generation"
            )
            assert properties["$ai_cache_read_input_tokens"] == 10318
            assert properties.get("$ai_cache_reporting_exclusive") is False
        finally:
            set_trace_processors([])
            processor.shutdown()

    def test_flat_cache_keys_keep_their_own_convention(
        self, processor, mock_client, mock_span
    ):
        """Flat cache keys come from custom models with their own convention, so
        no inclusive/exclusive flag is declared for them."""
        mock_span.span_data = GenerationSpanData(
            model="custom-model",
            usage={
                "input_tokens": 100,
                "output_tokens": 50,
                "cache_read_input_tokens": 60,
                "cache_creation_input_tokens": 30,
            },
        )

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        props = mock_client.capture_ai.call_args[1]["properties"]
        assert props["$ai_cache_read_input_tokens"] == 60
        assert props["$ai_cache_creation_input_tokens"] == 30
        assert "$ai_cache_reporting_exclusive" not in props

    def test_caller_cache_reporting_convention_takes_precedence(
        self, mock_client, mock_span
    ):
        """A processor-wide $ai_cache_reporting_exclusive overrides the default
        declared for nested OpenAI-shaped usage."""
        processor = PostHogTracingProcessor(
            client=mock_client,
            distinct_id="test-user",
            privacy_mode=False,
            properties={"$ai_cache_reporting_exclusive": True},
        )
        mock_span.span_data = GenerationSpanData(
            model="gpt-5-mini",
            usage={
                "input_tokens": 100,
                "output_tokens": 50,
                "input_tokens_details": {
                    "cached_tokens": 60,
                    "cache_write_tokens": 30,
                },
            },
        )

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        props = mock_client.capture_ai.call_args[1]["properties"]
        assert props["$ai_cache_read_input_tokens"] == 60
        assert props["$ai_cache_creation_input_tokens"] == 30
        assert props["$ai_cache_reporting_exclusive"] is True

    @pytest.mark.parametrize("cached_tokens", [0, 1000])
    @pytest.mark.parametrize("span_type", ["generation", "response", "response_usage"])
    def test_spans_read_cache_write_tokens(
        self, processor, mock_client, mock_span, span_type, cached_tokens
    ):
        """OpenAI counts cache writes inside input_tokens, apart from cached
        tokens. The first call of a conversation writes without reading."""
        from agents.usage import Usage, model_usage_to_span_usage
        from openai.types.responses import Response, ResponseUsage

        usage = ResponseUsage.model_validate(
            {
                "input_tokens": 10000,
                "output_tokens": 100,
                "total_tokens": 10100,
                "input_tokens_details": {
                    "cached_tokens": cached_tokens,
                    "cache_write_tokens": 8000,
                },
                "output_tokens_details": {"reasoning_tokens": 0},
            }
        )
        span_usage = model_usage_to_span_usage(
            Usage(
                requests=1,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                total_tokens=usage.total_tokens,
                input_tokens_details=usage.input_tokens_details,
                output_tokens_details=usage.output_tokens_details,
            )
        )
        if span_type == "generation":
            mock_span.span_data = GenerationSpanData(model="gpt-5.6", usage=span_usage)
        elif span_type == "response":
            response = Response.model_construct(
                id="resp_123", model="gpt-5.6", output=[], usage=usage
            )
            mock_span.span_data = ResponseSpanData(response=response, input="Hi")
        else:
            # trace_include_sensitive_data=False leaves only the span usage.
            mock_span.span_data = ResponseSpanData(usage=span_usage)

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        props = mock_client.capture_ai.call_args[1]["properties"]
        assert props["$ai_input_tokens"] == 10000
        assert props["$ai_cache_creation_input_tokens"] == 8000
        assert props.get("$ai_cache_read_input_tokens", 0) == cached_tokens
        assert props["$ai_cache_reporting_exclusive"] is False

    @pytest.mark.parametrize("span_type", ["generation", "response"])
    @pytest.mark.parametrize(
        "details",
        [
            {"cached_tokens": 0, "cache_write_tokens": 0},
            {"cached_tokens": 0, "cache_write_tokens": None},
            {"cached_tokens": 0},
            None,
        ],
    )
    def test_spans_without_cache_writes_report_none(
        self, processor, mock_client, mock_span, span_type, details
    ):
        span_data_class = (
            GenerationSpanData if span_type == "generation" else ResponseSpanData
        )
        mock_span.span_data = span_data_class(
            usage={
                "input_tokens": 100,
                "output_tokens": 50,
                "input_tokens_details": details,
            }
        )

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        props = mock_client.capture_ai.call_args[1]["properties"]
        assert props["$ai_input_tokens"] == 100
        assert "$ai_cache_creation_input_tokens" not in props
        assert "$ai_cache_reporting_exclusive" not in props

    def test_generation_span_reads_chat_completions_cache_write_tokens(
        self, processor, mock_client, mock_span
    ):
        mock_span.span_data = GenerationSpanData(
            model="gpt-5.6",
            usage={
                "prompt_tokens": 10000,
                "completion_tokens": 100,
                "prompt_tokens_details": {"cache_write_tokens": 8000},
            },
        )

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        props = mock_client.capture_ai.call_args[1]["properties"]
        assert props["$ai_input_tokens"] == 10000
        assert props["$ai_cache_creation_input_tokens"] == 8000
        assert props["$ai_cache_reporting_exclusive"] is False

    def test_function_span_mapping(self, processor, mock_client, mock_span):
        """Test FunctionSpanData maps to $ai_span event with type=tool."""
        span_data = FunctionSpanData(
            name="get_weather",
            input='{"city": "San Francisco"}',
            output="Sunny, 72F",
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]

        assert call_kwargs["event"] == "$ai_span"
        assert call_kwargs["properties"]["$ai_span_name"] == "get_weather"
        assert call_kwargs["properties"]["$ai_span_type"] == "tool"
        assert (
            call_kwargs["properties"]["$ai_input_state"] == '{"city": "San Francisco"}'
        )
        assert call_kwargs["properties"]["$ai_output_state"] == "Sunny, 72F"

    def test_agent_span_mapping(self, processor, mock_client, mock_span):
        """Test AgentSpanData maps to $ai_span event with type=agent."""
        span_data = AgentSpanData(
            name="CustomerServiceAgent",
            handoffs=["TechnicalAgent", "BillingAgent"],
            tools=["search", "get_order"],
            output_type="str",
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]

        assert call_kwargs["event"] == "$ai_span"
        assert call_kwargs["properties"]["$ai_span_name"] == "CustomerServiceAgent"
        assert call_kwargs["properties"]["$ai_span_type"] == "agent"
        assert call_kwargs["properties"]["$ai_agent_handoffs"] == [
            "TechnicalAgent",
            "BillingAgent",
        ]
        assert call_kwargs["properties"]["$ai_agent_tools"] == ["search", "get_order"]

    def test_handoff_span_mapping(self, processor, mock_client, mock_span):
        """Test HandoffSpanData maps to $ai_span event with type=handoff."""
        span_data = HandoffSpanData(
            from_agent="TriageAgent",
            to_agent="TechnicalAgent",
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]

        assert call_kwargs["event"] == "$ai_span"
        assert call_kwargs["properties"]["$ai_span_type"] == "handoff"
        assert call_kwargs["properties"]["$ai_handoff_from_agent"] == "TriageAgent"
        assert call_kwargs["properties"]["$ai_handoff_to_agent"] == "TechnicalAgent"
        assert (
            call_kwargs["properties"]["$ai_span_name"]
            == "TriageAgent -> TechnicalAgent"
        )

    def test_guardrail_span_mapping(self, processor, mock_client, mock_span):
        """Test GuardrailSpanData maps to $ai_span event with type=guardrail."""
        span_data = GuardrailSpanData(
            name="ContentFilter",
            triggered=True,
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]

        assert call_kwargs["event"] == "$ai_span"
        assert call_kwargs["properties"]["$ai_span_name"] == "ContentFilter"
        assert call_kwargs["properties"]["$ai_span_type"] == "guardrail"
        assert call_kwargs["properties"]["$ai_guardrail_triggered"] is True

    def test_custom_span_mapping(self, processor, mock_client, mock_span):
        """Test CustomSpanData maps to $ai_span event with type=custom."""
        span_data = CustomSpanData(
            name="database_query",
            data={"query": "SELECT * FROM users", "rows": 100},
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]

        assert call_kwargs["event"] == "$ai_span"
        assert call_kwargs["properties"]["$ai_span_name"] == "database_query"
        assert call_kwargs["properties"]["$ai_span_type"] == "custom"
        assert call_kwargs["properties"]["$ai_custom_data"] == {
            "query": "SELECT * FROM users",
            "rows": 100,
        }

    def test_privacy_mode_redacts_content(self, mock_client, mock_span):
        """Test that privacy_mode redacts input/output content."""
        processor = PostHogTracingProcessor(
            client=mock_client,
            distinct_id="test-user",
            privacy_mode=True,
        )

        span_data = GenerationSpanData(
            input=[{"role": "user", "content": "Secret message"}],
            output=[{"role": "assistant", "content": "Secret response"}],
            model="gpt-4o",
            usage={"input_tokens": 10, "output_tokens": 20},
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]

        # Content should be redacted
        assert call_kwargs["properties"]["$ai_input"] is None
        assert call_kwargs["properties"]["$ai_output_choices"] is None
        # Token counts should still be present
        assert call_kwargs["properties"]["$ai_input_tokens"] == 10
        assert call_kwargs["properties"]["$ai_output_tokens"] == 20

    def test_client_privacy_mode_redacts_content(self, mock_client, mock_span):
        mock_client.privacy_mode = True
        processor = PostHogTracingProcessor(client=mock_client)
        mock_span.span_data = GenerationSpanData(
            input=[{"role": "user", "content": "Secret message"}],
            output=[{"role": "assistant", "content": "Secret response"}],
            model="gpt-4o",
        )

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        properties = mock_client.capture_ai.call_args.kwargs["properties"]
        assert properties["$ai_input"] is None
        assert properties["$ai_output_choices"] is None

    def test_client_without_privacy_mode_captures_content(self, mock_span):
        client = SimpleNamespace(capture_ai=MagicMock())
        processor = PostHogTracingProcessor(client=client)
        mock_span.span_data = GenerationSpanData(
            input=[{"role": "user", "content": "Visible message"}],
            model="gpt-4o",
        )

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        properties = client.capture_ai.call_args.kwargs["properties"]
        assert properties["$ai_input"] == [
            {"role": "user", "content": "Visible message"}
        ]

    def test_generation_span_image_input_is_redacted(
        self, processor, mock_client, mock_span
    ):
        """Test that base64 image data URLs in generation span input are redacted."""
        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 400).decode()
        span_data = GenerationSpanData(
            input=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_image",
                            "image_url": f"data:image/png;base64,{png_b64}",
                        }
                    ],
                }
            ],
            output=[{"role": "assistant", "content": "ok"}],
            model="gpt-4o",
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        captured_input = call_kwargs["properties"]["$ai_input"]
        assert captured_input[0]["content"][0]["image_url"] == "[base64 image redacted]"

    def test_generation_span_bytes_input_becomes_base64_in_passthrough_mode(
        self, processor, mock_client, mock_span
    ):
        """Test that raw bytes content becomes a base64 string under multimodal passthrough."""
        mock_client.enable_full_ai_capture = True
        raw = b"\x00\x01\x02\x03"
        span_data = GenerationSpanData(
            input=[{"role": "user", "content": raw}],
            output=[],
            model="gpt-4o",
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        captured_input = call_kwargs["properties"]["$ai_input"]
        assert captured_input[0]["content"] == base64.b64encode(raw).decode()

    def test_response_span_image_output_is_redacted(
        self, processor, mock_client, mock_span
    ):
        """Test that base64 image data URLs in response span output are redacted."""
        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 400).decode()
        mock_response = MagicMock()
        mock_response.id = "resp_123"
        mock_response.model = "gpt-4o"
        mock_response.output = [
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_image",
                        "image_url": f"data:image/png;base64,{png_b64}",
                    }
                ],
            }
        ]
        mock_response.usage = MagicMock()
        mock_response.usage.input_tokens = 1
        mock_response.usage.output_tokens = 1
        mock_response.usage.cost = None

        span_data = ResponseSpanData(response=mock_response, input="draw a cat")
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        captured_output = call_kwargs["properties"]["$ai_output_choices"]
        assert (
            captured_output[0]["content"][0]["image_url"] == "[base64 image redacted]"
        )

    def test_error_handling_in_span(self, processor, mock_client, mock_span):
        """Test that span errors are captured correctly."""
        span_data = GenerationSpanData(model="gpt-4o")
        mock_span.span_data = span_data
        mock_span.error = {"message": "Rate limit exceeded", "data": {"code": 429}}

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]

        assert call_kwargs["properties"]["$ai_is_error"] is True
        assert call_kwargs["properties"]["$ai_error"] == "Rate limit exceeded"

    def test_generation_span_includes_total_tokens(
        self, processor, mock_client, mock_span
    ):
        """Test that $ai_total_tokens is calculated and included."""
        span_data = GenerationSpanData(
            model="gpt-4o",
            usage={"input_tokens": 100, "output_tokens": 50},
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["properties"]["$ai_total_tokens"] == 150

    def test_error_type_categorization_model_behavior(
        self, processor, mock_client, mock_span
    ):
        """Test that ModelBehaviorError is categorized correctly."""
        span_data = GenerationSpanData(model="gpt-4o")
        mock_span.span_data = span_data
        mock_span.error = {
            "message": "ModelBehaviorError: Invalid JSON output",
            "type": "ModelBehaviorError",
        }

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["properties"]["$ai_error_type"] == "model_behavior_error"

    def test_error_type_categorization_user_error(
        self, processor, mock_client, mock_span
    ):
        """Test that UserError is categorized correctly."""
        span_data = GenerationSpanData(model="gpt-4o")
        mock_span.span_data = span_data
        mock_span.error = {"message": "UserError: Tool failed", "type": "UserError"}

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["properties"]["$ai_error_type"] == "user_error"

    def test_error_type_categorization_input_guardrail(
        self, processor, mock_client, mock_span
    ):
        """Test that InputGuardrailTripwireTriggered is categorized correctly."""
        span_data = GenerationSpanData(model="gpt-4o")
        mock_span.span_data = span_data
        mock_span.error = {
            "message": "InputGuardrailTripwireTriggered: Content blocked"
        }

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert (
            call_kwargs["properties"]["$ai_error_type"] == "input_guardrail_triggered"
        )

    def test_error_type_categorization_output_guardrail(
        self, processor, mock_client, mock_span
    ):
        """Test that OutputGuardrailTripwireTriggered is categorized correctly."""
        span_data = GenerationSpanData(model="gpt-4o")
        mock_span.span_data = span_data
        mock_span.error = {
            "message": "OutputGuardrailTripwireTriggered: Response blocked"
        }

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert (
            call_kwargs["properties"]["$ai_error_type"] == "output_guardrail_triggered"
        )

    def test_error_type_categorization_max_turns(
        self, processor, mock_client, mock_span
    ):
        """Test that MaxTurnsExceeded is categorized correctly."""
        span_data = GenerationSpanData(model="gpt-4o")
        mock_span.span_data = span_data
        mock_span.error = {"message": "MaxTurnsExceeded: Agent exceeded maximum turns"}

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["properties"]["$ai_error_type"] == "max_turns_exceeded"

    def test_error_type_categorization_unknown(self, processor, mock_client, mock_span):
        """Test that unknown errors are categorized as unknown."""
        span_data = GenerationSpanData(model="gpt-4o")
        mock_span.span_data = span_data
        mock_span.error = {"message": "Some random error occurred"}

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["properties"]["$ai_error_type"] == "unknown"

    def test_response_span_with_output_and_total_tokens(
        self, processor, mock_client, mock_span
    ):
        """Test ResponseSpanData includes output choices and total tokens."""
        # Create a mock response object
        mock_response = MagicMock()
        mock_response.id = "resp_123"
        mock_response.model = "gpt-4o"
        mock_response.output = [{"type": "message", "content": "Hello!"}]
        mock_response.usage = MagicMock()
        mock_response.usage.input_tokens = 25
        mock_response.usage.output_tokens = 10
        mock_response.usage.cost = None

        span_data = ResponseSpanData(
            response=mock_response,
            input="Hello, world!",
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]

        assert call_kwargs["event"] == "$ai_generation"
        assert call_kwargs["properties"]["$ai_total_tokens"] == 35
        assert call_kwargs["properties"]["$ai_output_choices"] == [
            {"type": "message", "content": "Hello!"}
        ]
        assert call_kwargs["properties"]["$ai_response_id"] == "resp_123"
        assert "$ai_total_cost_usd" not in call_kwargs["properties"]

    @pytest.mark.parametrize("total_cost_usd", [0.01234, 0.0])
    def test_response_span_includes_total_cost(
        self, processor, mock_client, mock_span, total_cost_usd
    ):
        """Test ResponseSpanData includes a pre-calculated total cost."""
        mock_response = MagicMock()
        mock_response.id = "resp_123"
        mock_response.model = "gpt-4o"
        mock_response.output = []
        mock_response.usage = MagicMock()
        mock_response.usage.input_tokens = 25
        mock_response.usage.output_tokens = 10
        mock_response.usage.cost = total_cost_usd

        mock_span.span_data = ResponseSpanData(response=mock_response)

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["properties"]["$ai_total_cost_usd"] == total_cost_usd

    def test_speech_span_with_pass_through_properties(
        self, processor, mock_client, mock_span
    ):
        """Test SpeechSpanData includes pass-through properties."""
        span_data = SpeechSpanData(
            input="Hello, how can I help you?",
            output="base64_audio_data",
            output_format="pcm",
            model="tts-1",
            model_config={"voice": "alloy", "speed": 1.0},
            first_content_at="2024-01-01T00:00:00.500Z",
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]

        assert call_kwargs["event"] == "$ai_span"
        assert call_kwargs["properties"]["$ai_span_type"] == "speech"
        assert call_kwargs["properties"]["$ai_model"] == "tts-1"
        # Pass-through properties (no $ai_ prefix)
        assert (
            call_kwargs["properties"]["first_content_at"] == "2024-01-01T00:00:00.500Z"
        )
        assert call_kwargs["properties"]["audio_output_format"] == "pcm"
        assert call_kwargs["properties"]["model_config"] == {
            "voice": "alloy",
            "speed": 1.0,
        }
        # Text input should be captured
        assert call_kwargs["properties"]["$ai_input"] == "Hello, how can I help you?"

    def test_transcription_span_with_pass_through_properties(
        self, processor, mock_client, mock_span
    ):
        """Test TranscriptionSpanData includes pass-through properties."""
        span_data = TranscriptionSpanData(
            input="base64_audio_data",
            input_format="pcm",
            output="This is the transcribed text.",
            model="whisper-1",
            model_config={"language": "en"},
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]

        assert call_kwargs["event"] == "$ai_span"
        assert call_kwargs["properties"]["$ai_span_type"] == "transcription"
        assert call_kwargs["properties"]["$ai_model"] == "whisper-1"
        # Pass-through properties (no $ai_ prefix)
        assert call_kwargs["properties"]["audio_input_format"] == "pcm"
        assert call_kwargs["properties"]["model_config"] == {"language": "en"}
        # Transcription output should be captured
        assert (
            call_kwargs["properties"]["$ai_output_state"]
            == "This is the transcribed text."
        )

    def test_transcription_span_audio_input_redacted(
        self, processor, mock_client, mock_span
    ):
        """Transcription input is base64 audio, not text — a bare string the
        structural redactor can't recognize, so it must be redacted here."""
        b64 = base64.b64encode(b"\x00" * 1000).decode()
        span_data = TranscriptionSpanData(
            input=b64,
            input_format="pcm",
            output="This is the transcribed text.",
            model="whisper-1",
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["properties"]["$ai_input"] == "[base64 audio redacted]"

    def test_transcription_span_audio_input_passthrough(
        self, processor, mock_client, mock_span
    ):
        """Under multimodal passthrough the raw audio is kept intact."""
        mock_client.enable_full_ai_capture = True
        b64 = base64.b64encode(b"\x00" * 1000).decode()
        span_data = TranscriptionSpanData(
            input=b64,
            input_format="pcm",
            output="This is the transcribed text.",
            model="whisper-1",
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["properties"]["$ai_input"] == b64

    def test_latency_calculation(self, processor, mock_client, mock_span):
        """Test that latency is calculated correctly."""
        span_data = GenerationSpanData(model="gpt-4o")
        mock_span.span_data = span_data

        with patch("time.time") as mock_time:
            mock_time.return_value = 1000.0
            processor.on_span_start(mock_span)

            mock_time.return_value = 1001.5  # 1.5 seconds later
            processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["properties"]["$ai_latency"] == pytest.approx(1.5, rel=0.01)

    def test_groups_included_in_events(self, mock_client, mock_trace, mock_span):
        """Test that groups are included in captured events."""
        processor = PostHogTracingProcessor(
            client=mock_client,
            distinct_id="test-user",
            groups={"company": "acme", "team": "engineering"},
        )

        processor.on_trace_start(mock_trace)
        processor.on_trace_end(mock_trace)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["groups"] == {"company": "acme", "team": "engineering"}

    def test_additional_properties_included(self, mock_client, mock_trace):
        """Test that additional properties are included in events."""
        processor = PostHogTracingProcessor(
            client=mock_client,
            distinct_id="test-user",
            properties={"environment": "production", "version": "1.0"},
        )

        processor.on_trace_start(mock_trace)
        processor.on_trace_end(mock_trace)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["properties"]["environment"] == "production"
        assert call_kwargs["properties"]["version"] == "1.0"

    def test_shutdown_clears_state(self, processor):
        """Test that shutdown clears internal state."""
        processor._span_start_times["span_1"] = 1000.0
        processor._trace_metadata["trace_1"] = {"name": "test"}

        processor.shutdown()

        assert len(processor._span_start_times) == 0
        assert len(processor._trace_metadata) == 0

    def test_force_flush_calls_client_flush(self, processor, mock_client):
        """Test that force_flush calls client.flush()."""
        processor.force_flush()
        mock_client.flush.assert_called_once()

    def test_generation_span_with_no_usage(self, processor, mock_client, mock_span):
        """Test GenerationSpanData with no usage data omits the token counts."""
        span_data = GenerationSpanData(model="gpt-4o")
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert "$ai_input_tokens" not in call_kwargs["properties"]
        assert "$ai_output_tokens" not in call_kwargs["properties"]
        assert "$ai_total_tokens" not in call_kwargs["properties"]

    def test_generation_span_with_partial_usage(
        self, processor, mock_client, mock_span
    ):
        """Test GenerationSpanData with only input_tokens present."""
        span_data = GenerationSpanData(
            model="gpt-4o",
            usage={"input_tokens": 42},
        )
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["properties"]["$ai_input_tokens"] == 42
        # The output side was never reported, so it is omitted rather than 0;
        # the total is the sum of the reported sides.
        assert "$ai_output_tokens" not in call_kwargs["properties"]
        assert call_kwargs["properties"]["$ai_total_tokens"] == 42

    def test_error_type_categorization_by_type_field_only(
        self, processor, mock_client, mock_span
    ):
        """Test error categorization works when only the type field matches."""
        span_data = GenerationSpanData(model="gpt-4o")
        mock_span.span_data = span_data
        mock_span.error = {
            "message": "Something went wrong",
            "type": "ModelBehaviorError",
        }

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["properties"]["$ai_error_type"] == "model_behavior_error"

    def test_distinct_id_resolved_from_trace_for_spans(
        self, mock_client, mock_trace, mock_span
    ):
        """Test that spans use the distinct_id resolved at trace start."""

        def resolver(trace):
            return f"user-{trace.name}"

        processor = PostHogTracingProcessor(
            client=mock_client,
            distinct_id=resolver,
        )

        # Start trace - this resolves and stores distinct_id
        processor.on_trace_start(mock_trace)
        mock_client.capture_ai.reset_mock()

        # End a span - should use the stored distinct_id from trace
        span_data = GenerationSpanData(model="gpt-4o")
        mock_span.span_data = span_data

        processor.on_span_start(mock_span)
        processor.on_span_end(mock_span)

        call_kwargs = mock_client.capture_ai.call_args[1]
        assert call_kwargs["distinct_id"] == "user-Test Workflow"

    def test_eviction_of_stale_entries(self, mock_client):
        """Test that stale entries are evicted when max is exceeded."""
        processor = PostHogTracingProcessor(
            client=mock_client,
            distinct_id="test-user",
        )
        processor._max_tracked_entries = 10

        # Fill beyond max
        for i in range(15):
            processor._span_start_times[f"span_{i}"] = float(i)
            processor._trace_metadata[f"trace_{i}"] = {"name": f"trace_{i}"}

        processor._evict_stale_entries()

        # Should have evicted half
        assert len(processor._span_start_times) <= 10
        assert len(processor._trace_metadata) <= 10


class TestEnsureSerializableCycleGuard:
    def test_self_referencing_dict_returns_circular_marker(self):
        node = {"a": 1}
        node["self"] = node

        result = _ensure_serializable(node)

        assert result["a"] == 1
        assert result["self"] == "<circular>"

    def test_self_referencing_list_returns_circular_marker(self):
        node = [1, 2]
        node.append(node)

        result = _ensure_serializable(node)

        assert result[:2] == [1, 2]
        assert result[2] == "<circular>"


class TestInstrumentHelper:
    """Tests for the instrument() convenience function."""

    def test_instrument_registers_processor(self, mock_client):
        """Test that instrument() registers a processor."""
        with patch("agents.tracing.add_trace_processor") as mock_add:
            processor = instrument(
                client=mock_client,
                distinct_id="test-user",
            )

            mock_add.assert_called_once_with(processor)
            assert isinstance(processor, PostHogTracingProcessor)

    def test_instrument_with_privacy_mode(self, mock_client):
        """Test instrument() respects privacy_mode."""
        with patch("agents.tracing.add_trace_processor"):
            processor = instrument(
                client=mock_client,
                privacy_mode=True,
            )

            assert processor._privacy_mode is True

    def test_instrument_with_groups_and_properties(self, mock_client):
        """Test instrument() accepts groups and properties."""
        with patch("agents.tracing.add_trace_processor"):
            processor = instrument(
                client=mock_client,
                groups={"company": "acme"},
                properties={"env": "test"},
            )

            assert processor._groups == {"company": "acme"}
            assert processor._properties == {"env": "test"}

    @pytest.mark.parametrize(
        "case",
        POSTHOG_OPTIONS_CASES,
        ids=[case[0] for case in POSTHOG_OPTIONS_CASES],
    )
    def test_instrument_options_reach_trace_and_span_events(
        self, mock_client, mock_trace, mock_span, caplog, case
    ):
        _, distinct_id, options, expected, warns = case

        with caplog.at_level(logging.WARNING, logger="posthog"):
            with patch("agents.tracing.add_trace_processor"):
                processor = instrument(
                    client=mock_client, distinct_id=distinct_id, options=options
                )
            processor.on_trace_start(mock_trace)
            mock_span.span_data = GenerationSpanData(model="gpt-4o")
            processor.on_span_start(mock_span)
            processor.on_span_end(mock_span)
            processor.on_trace_end(mock_trace)

        calls = mock_client.capture_ai.call_args_list
        assert [call.kwargs["event"] for call in calls] == [
            "$ai_generation",
            "$ai_trace",
        ]
        for call in calls:
            assert_captured_options(call.kwargs, expected, warns, caplog)


class TestCapturePolicy:
    def test_processor_groups_are_forwarded(self, mock_client):
        processor = PostHogTracingProcessor(
            client=mock_client,
            groups={"company": "acme"},
        )

        processor._capture_event("$ai_trace", {})

        assert mock_client.capture_ai.call_args.kwargs["groups"] == {"company": "acme"}

    def test_capture_errors_are_logged_and_suppressed(self, mock_client, caplog):
        mock_client.capture_ai.side_effect = RuntimeError("capture failed")
        processor = PostHogTracingProcessor(client=mock_client)

        with caplog.at_level(logging.DEBUG, logger="posthog"):
            processor._capture_event("$ai_trace", {})

        assert "Failed to capture PostHog event: capture failed" in caplog.text


class TestContextDistinctId:
    def test_context_distinct_id_used_for_spans_and_traces(
        self, mock_client, mock_trace, mock_span
    ):
        from posthog import identify_context, new_context

        processor = PostHogTracingProcessor(client=mock_client)
        mock_span.span_data = GenerationSpanData(model="gpt-4o")

        with new_context():
            identify_context("context-user")
            processor.on_trace_start(mock_trace)
            processor.on_span_start(mock_span)
            processor.on_span_end(mock_span)
            processor.on_trace_end(mock_trace)

        calls = mock_client.capture_ai.call_args_list
        assert [call.kwargs["event"] for call in calls] == [
            "$ai_generation",
            "$ai_trace",
        ]
        for call in calls:
            assert call.kwargs["distinct_id"] == "context-user"
            assert "options" not in call.kwargs

    def test_explicit_distinct_id_wins_over_context(
        self, mock_client, mock_trace, mock_span
    ):
        from posthog import identify_context, new_context

        processor = PostHogTracingProcessor(
            client=mock_client,
            distinct_id="explicit-user",
        )
        mock_span.span_data = GenerationSpanData(model="gpt-4o")

        with new_context():
            identify_context("context-user")
            processor.on_trace_start(mock_trace)
            processor.on_span_start(mock_span)
            processor.on_span_end(mock_span)
            processor.on_trace_end(mock_trace)

        for call in mock_client.capture_ai.call_args_list:
            assert call.kwargs["distinct_id"] == "explicit-user"
            assert "options" not in call.kwargs

    def test_callable_returning_none_falls_back_to_context(
        self, mock_client, mock_trace, mock_span
    ):
        from posthog import identify_context, new_context

        processor = PostHogTracingProcessor(
            client=mock_client,
            distinct_id=lambda _trace: None,
        )
        mock_span.span_data = GenerationSpanData(model="gpt-4o")

        with new_context():
            identify_context("context-user")
            processor.on_trace_start(mock_trace)
            processor.on_span_start(mock_span)
            processor.on_span_end(mock_span)
            processor.on_trace_end(mock_trace)

        for call in mock_client.capture_ai.call_args_list:
            assert call.kwargs["distinct_id"] == "context-user"
            assert "options" not in call.kwargs

    def test_zero_distinct_id_preserved_over_context(self, mock_client):
        from posthog import identify_context, new_context

        processor = PostHogTracingProcessor(client=mock_client)
        with new_context():
            identify_context("context-user")
            processor._capture_event("$ai_trace", {"$ai_trace_id": "trace_1"}, 0)

        call_kwargs = mock_client.capture_ai.call_args.kwargs
        assert call_kwargs["distinct_id"] == 0
        assert "options" not in call_kwargs
