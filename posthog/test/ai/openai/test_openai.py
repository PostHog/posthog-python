import json
import logging
import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

try:
    from openai import NOT_GIVEN
    from openai.types.chat import ChatCompletion, ChatCompletionMessage
    from openai.types.chat.chat_completion import Choice
    from openai.types.chat.chat_completion_chunk import (
        ChatCompletionChunk,
        ChoiceDelta,
    )
    from openai.types.chat.chat_completion_chunk import Choice as ChoiceChunk
    from openai.types.chat.chat_completion_message_tool_call import (
        ChatCompletionMessageToolCall,
        Function,
    )
    from openai.types.completion_usage import CompletionUsage
    from openai.types.create_embedding_response import CreateEmbeddingResponse, Usage
    from openai.types.embedding import Embedding
    from openai.types.responses import (
        ParsedResponse,
        Response,
        ResponseCompletedEvent,
        ResponseFailedEvent,
        ResponseFunctionToolCall,
        ResponseOutputMessage,
        ResponseOutputText,
    )
    from openai.types.responses.parsed_response import (
        ParsedResponseOutputMessage,
        ParsedResponseOutputText,
    )

    from posthog.ai.openai import OpenAI
    from posthog.ai.openai.openai_async import AsyncOpenAI
    from posthog.ai.openai.wrapper_utils import reset_fallback_warnings
    from posthog.test.ai.utils import (
        POSTHOG_OPTIONS_CASES,
        RecordingAsyncStream,
        RecordingStream,
        assert_captured_options,
        make_response_usage,
        posthog_call_kwargs,
    )

    OPENAI_AVAILABLE = True
except ImportError:
    OPENAI_AVAILABLE = False

# Skip all tests if OpenAI is not available
pytestmark = pytest.mark.skipif(
    not OPENAI_AVAILABLE, reason="OpenAI package is not available"
)


@pytest.fixture
def mock_openai_response():
    return ChatCompletion(
        id="test",
        model="gpt-4",
        object="chat.completion",
        created=int(time.time()),
        choices=[
            Choice(
                finish_reason="stop",
                index=0,
                message=ChatCompletionMessage(
                    content="Test response",
                    role="assistant",
                ),
            )
        ],
        usage=CompletionUsage(
            completion_tokens=10,
            prompt_tokens=20,
            total_tokens=30,
        ),
    )


@pytest.fixture
def mock_openai_response_with_responses_api():
    return Response(
        id="test",
        model="gpt-4o-mini",
        object="response",
        created_at=1741476542,
        status="completed",
        error=None,
        incomplete_details=None,
        instructions=None,
        max_output_tokens=None,
        tools=[],
        tool_choice="auto",
        output=[
            ResponseOutputMessage(
                id="msg_123",
                type="message",
                role="assistant",
                status="completed",
                content=[
                    ResponseOutputText(
                        type="output_text",
                        text="Test response",
                        annotations=[],
                    )
                ],
            )
        ],
        parallel_tool_calls=True,
        previous_response_id=None,
        usage=make_response_usage(
            input_tokens=10,
            output_tokens=10,
            total_tokens=20,
            reasoning_tokens=15,
        ),
        user=None,
        metadata={},
    )


@pytest.fixture
def mock_parsed_response():
    return ParsedResponse(
        id="test",
        model="gpt-4o-2024-08-06",
        object="response",
        created_at=1741476542,
        status="completed",
        error=None,
        incomplete_details=None,
        instructions=None,
        max_output_tokens=None,
        tools=[],
        tool_choice="auto",
        output=[
            ParsedResponseOutputMessage(
                id="msg_123",
                type="message",
                role="assistant",
                status="completed",
                content=[
                    ParsedResponseOutputText(
                        type="output_text",
                        text='{"name": "Science Fair", "date": "Friday", "participants": ["Alice", "Bob"]}',
                        annotations=[],
                        parsed={
                            "name": "Science Fair",
                            "date": "Friday",
                            "participants": ["Alice", "Bob"],
                        },
                    )
                ],
            )
        ],
        output_parsed={
            "name": "Science Fair",
            "date": "Friday",
            "participants": ["Alice", "Bob"],
        },
        parallel_tool_calls=True,
        previous_response_id=None,
        usage=make_response_usage(
            input_tokens=15,
            output_tokens=20,
            total_tokens=35,
            reasoning_tokens=5,
        ),
        user=None,
        metadata={},
    )


@pytest.fixture
def mock_embedding_response():
    return CreateEmbeddingResponse(
        data=[
            Embedding(
                embedding=[0.1, 0.2, 0.3],
                index=0,
                object="embedding",
            )
        ],
        model="text-embedding-3-small",
        object="list",
        usage=Usage(
            prompt_tokens=10,
            total_tokens=10,
        ),
    )


@pytest.fixture
def mock_openai_response_with_cached_tokens():
    return ChatCompletion(
        id="test",
        model="gpt-4",
        object="chat.completion",
        created=int(time.time()),
        choices=[
            Choice(
                finish_reason="stop",
                index=0,
                message=ChatCompletionMessage(
                    content="Test response",
                    role="assistant",
                ),
            )
        ],
        usage=CompletionUsage(
            completion_tokens=10,
            prompt_tokens=20,
            total_tokens=30,
            prompt_tokens_details={"cached_tokens": 15},
        ),
    )


@pytest.fixture
def mock_openai_response_with_null_token_details():
    return ChatCompletion(
        id="test",
        model="gpt-4",
        object="chat.completion",
        created=int(time.time()),
        choices=[
            Choice(
                finish_reason="stop",
                index=0,
                message=ChatCompletionMessage(
                    content="Test response",
                    role="assistant",
                ),
            )
        ],
        usage=CompletionUsage(
            completion_tokens=10,
            prompt_tokens=20,
            total_tokens=30,
            prompt_tokens_details={"cached_tokens": None},
            completion_tokens_details={"reasoning_tokens": None},
        ),
    )


@pytest.fixture
def mock_openai_response_with_tool_calls():
    return ChatCompletion(
        id="test",
        model="gpt-4",
        object="chat.completion",
        created=int(time.time()),
        choices=[
            Choice(
                finish_reason="stop",
                index=0,
                message=ChatCompletionMessage(
                    content="I'll check the weather for you.",
                    role="assistant",
                ),
            ),
            Choice(
                finish_reason="stop",
                index=1,
                message=ChatCompletionMessage(
                    content=" Let me look that up.",
                    role="assistant",
                ),
            ),
            Choice(
                finish_reason="tool_calls",
                index=2,
                message=ChatCompletionMessage(
                    content=None,
                    role="assistant",
                    tool_calls=[
                        ChatCompletionMessageToolCall(
                            id="call_abc123",
                            type="function",
                            function=Function(
                                name="get_weather",
                                arguments='{"location": "San Francisco", "unit": "celsius"}',
                            ),
                        )
                    ],
                ),
            ),
        ],
        usage=CompletionUsage(
            completion_tokens=15,
            prompt_tokens=20,
            total_tokens=35,
        ),
    )


@pytest.fixture
def mock_openai_response_tool_calls_only():
    return ChatCompletion(
        id="test",
        model="gpt-4",
        object="chat.completion",
        created=int(time.time()),
        choices=[
            Choice(
                finish_reason="tool_calls",
                index=0,
                message=ChatCompletionMessage(
                    content=None,
                    role="assistant",
                    tool_calls=[
                        ChatCompletionMessageToolCall(
                            id="call_def456",
                            type="function",
                            function=Function(
                                name="get_weather",
                                arguments='{"location": "New York"}',
                            ),
                        )
                    ],
                ),
            )
        ],
        usage=CompletionUsage(
            completion_tokens=10,
            prompt_tokens=25,
            total_tokens=35,
        ),
    )


@pytest.fixture
def mock_responses_api_with_tool_calls():
    return Response(
        id="resp_123",
        object="response",
        created_at=int(time.time()),
        model="gpt-4o-mini",
        status="completed",
        error=None,
        incomplete_details=None,
        instructions=None,
        max_output_tokens=None,
        tools=[],
        tool_choice="auto",
        parallel_tool_calls=True,
        output=[
            ResponseOutputMessage(
                id="msg_456",
                type="message",
                role="assistant",
                status="completed",
                content=[
                    ResponseOutputText(
                        type="output_text",
                        text="I'll help you with the weather.",
                        annotations=[],
                    ),
                    ResponseOutputText(
                        type="output_text",
                        text=" Let me check that for you.",
                        annotations=[],
                    ),
                ],
            ),
            ResponseFunctionToolCall(
                id="fc_789",
                type="function_call",
                name="get_weather",
                call_id="call_xyz789",
                arguments='{"location": "Chicago"}',
                status="completed",
            ),
        ],
        usage=make_response_usage(
            input_tokens=30,
            output_tokens=20,
            total_tokens=50,
        ),
        previous_response_id=None,
        user=None,
        metadata={},
    )


def test_basic_completion(mock_client, mock_openai_response):
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_openai_response,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
            posthog_properties={"foo": "bar"},
        )

        assert response == mock_openai_response
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        assert call_args["distinct_id"] == "test-id"
        assert call_args["event"] == "$ai_generation"
        assert props["$ai_provider"] == "openai"
        assert props["$ai_model"] == "gpt-4"
        assert props["$ai_input"] == [{"role": "user", "content": "Hello"}]
        assert props["$ai_output_choices"] == [
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "Test response"}],
            }
        ]
        assert props["$ai_input_tokens"] == 20
        assert props["$ai_output_tokens"] == 10
        assert props["$ai_http_status"] == 200
        assert props["foo"] == "bar"
        assert props["$ai_stop_reason"] == "stop"
        assert isinstance(props["$ai_latency"], float)
        # Verify raw usage metadata is passed for backend processing
        assert "$ai_usage" in props
        assert props["$ai_usage"] is not None
        # Verify it's JSON-serializable
        json.dumps(props["$ai_usage"])
        # Verify it has expected structure
        assert isinstance(props["$ai_usage"], dict)
        assert "prompt_tokens" in props["$ai_usage"]
        assert "completion_tokens" in props["$ai_usage"]


def test_embeddings(mock_client, mock_embedding_response):
    with patch(
        "openai.resources.embeddings.Embeddings.create",
        return_value=mock_embedding_response,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.embeddings.create(
            model="text-embedding-3-small",
            input="Hello world",
            posthog_distinct_id="test-id",
            posthog_properties={"foo": "bar"},
        )

        assert response == mock_embedding_response
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        assert call_args["distinct_id"] == "test-id"
        assert call_args["event"] == "$ai_embedding"
        assert props["$ai_provider"] == "openai"
        assert props["$ai_model"] == "text-embedding-3-small"
        assert props["$ai_input"] == "Hello world"
        assert props["$ai_input_tokens"] == 10
        assert props["$ai_http_status"] == 200
        assert props["foo"] == "bar"
        assert isinstance(props["$ai_latency"], float)


def test_embeddings_use_context_distinct_id(mock_client, mock_embedding_response):
    from posthog import identify_context, new_context

    with patch(
        "openai.resources.embeddings.Embeddings.create",
        return_value=mock_embedding_response,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        with new_context():
            identify_context("context-user")
            client.embeddings.create(model="text-embedding-3-small", input="Hello")

    call_args = mock_client.capture_ai.call_args[1]
    assert call_args["distinct_id"] == "context-user"
    assert call_args["event"] == "$ai_embedding"
    assert "options" not in call_args


@pytest.mark.parametrize("stream_options", [None, NOT_GIVEN, {"foo": "bar"}])
def test_streaming_stream_options_are_not_mutated(
    mock_client, streaming_tool_call_chunks, stream_options
):
    captured = {}

    def mock_create(self, **kwargs):
        captured["kwargs"] = kwargs
        return iter(streaming_tool_call_chunks)

    with patch("openai.resources.chat.completions.Completions.create", new=mock_create):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        stream = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            stream=True,
            stream_options=stream_options,
        )
        list(stream)

    sent = captured["kwargs"]["stream_options"]
    assert sent["include_usage"] is True
    if isinstance(stream_options, dict):
        assert sent == {"foo": "bar", "include_usage": True}
        assert stream_options == {"foo": "bar"}


def test_embeddings_error(mock_client):
    with patch(
        "openai.resources.embeddings.Embeddings.create",
        side_effect=Exception("Test error"),
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        with pytest.raises(Exception, match="Test error"):
            client.embeddings.create(
                model="text-embedding-3-small",
                input="Hello world",
                posthog_distinct_id="test-id",
            )

    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]
    assert call_args["distinct_id"] == "test-id"
    assert call_args["event"] == "$ai_embedding"
    assert props["$ai_model"] == "text-embedding-3-small"
    assert props["$ai_input"] == "Hello world"
    assert props["$ai_is_error"] is True
    assert props["$ai_error"] == "Test error"
    assert props["$ai_http_status"] == 0
    assert "$ai_input_tokens" not in props


def test_groups(mock_client, mock_openai_response):
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_openai_response,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
            posthog_groups={"company": "test_company"},
        )

        assert response == mock_openai_response
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]

        assert call_args["groups"] == {"company": "test_company"}


def test_privacy_mode_local(mock_client, mock_openai_response):
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_openai_response,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
            posthog_privacy_mode=True,
        )

        assert response == mock_openai_response
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]
        assert props["$ai_input"] is None
        assert props["$ai_output_choices"] is None


def test_privacy_mode_global(mock_client, mock_openai_response):
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_openai_response,
    ):
        mock_client.privacy_mode = True
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
            posthog_privacy_mode=False,
        )

        assert response == mock_openai_response
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]
        assert props["$ai_input"] is None
        assert props["$ai_output_choices"] is None


def test_error(mock_client, mock_openai_response):
    with patch(
        "openai.resources.chat.completions.Completions.create",
        side_effect=Exception("Test error"),
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        with pytest.raises(Exception):
            client.chat.completions.create(
                model="gpt-4", messages=[{"role": "user", "content": "Hello"}]
            )

        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]
        assert props["$ai_is_error"] is True
        assert props["$ai_error"] == "Test error"


def test_cached_tokens(mock_client, mock_openai_response_with_cached_tokens):
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_openai_response_with_cached_tokens,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
            posthog_properties={"foo": "bar"},
        )

        assert response == mock_openai_response_with_cached_tokens
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        assert call_args["distinct_id"] == "test-id"
        assert call_args["event"] == "$ai_generation"
        assert props["$ai_provider"] == "openai"
        assert props["$ai_model"] == "gpt-4"
        assert props["$ai_input"] == [{"role": "user", "content": "Hello"}]
        assert props["$ai_output_choices"] == [
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "Test response"}],
            }
        ]
        assert props["$ai_input_tokens"] == 20
        assert props["$ai_output_tokens"] == 10
        assert props["$ai_cache_read_input_tokens"] == 15
        assert props["$ai_http_status"] == 200
        assert props["foo"] == "bar"
        assert isinstance(props["$ai_latency"], float)


@pytest.mark.parametrize("stream", [False, True])
def test_responses_cache_write_tokens(
    mock_client, mock_openai_response_with_responses_api, stream
):
    response = mock_openai_response_with_responses_api.model_copy(
        update={
            "usage": make_response_usage(
                input_tokens=100,
                output_tokens=10,
                total_tokens=110,
                cached_tokens=20,
                cache_write_tokens=50,
            )
        }
    )
    provider_result = (
        [
            ResponseCompletedEvent(
                type="response.completed", sequence_number=0, response=response
            )
        ]
        if stream
        else response
    )
    with patch(
        "openai.resources.responses.Responses.create", return_value=provider_result
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        result = client.responses.create(
            model="gpt-4o-mini",
            input="Hello",
            stream=stream,
            posthog_distinct_id="test-id",
        )
        if stream:
            list(result)

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_input_tokens"] == 100
    assert props["$ai_cache_read_input_tokens"] == 20
    assert props["$ai_cache_creation_input_tokens"] == 50


@pytest.mark.parametrize("stream", [False, True])
def test_chat_cache_write_tokens(mock_client, mock_openai_response, stream):
    usage = CompletionUsage(
        prompt_tokens=100,
        completion_tokens=10,
        total_tokens=110,
        prompt_tokens_details={"cached_tokens": 20, "cache_write_tokens": 50},
    )
    provider_result = (
        [
            ChatCompletionChunk(
                id="chunk",
                model="gpt-4",
                object="chat.completion.chunk",
                created=0,
                choices=[],
                usage=usage,
            )
        ]
        if stream
        else mock_openai_response.model_copy(update={"usage": usage})
    )
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=provider_result,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        result = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            stream=stream,
            posthog_distinct_id="test-id",
        )
        if stream:
            list(result)

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_input_tokens"] == 100
    assert props["$ai_cache_read_input_tokens"] == 20
    assert props["$ai_cache_creation_input_tokens"] == 50


@pytest.mark.parametrize("stream", [False, True])
def test_chat_cache_tokens_declare_inclusive_reporting(
    mock_client, mock_openai_response, stream
):
    # A Claude model served through an OpenAI-compatible host (e.g. OpenRouter)
    # reports OpenAI-shaped usage: prompt_tokens includes the cached tokens.
    # Without the declaration, ingestion infers Anthropic's exclusive
    # convention from the model name and bills the cached tokens twice.
    model = "anthropic/claude-sonnet-4.5"
    usage = CompletionUsage(
        prompt_tokens=100,
        completion_tokens=10,
        total_tokens=110,
        prompt_tokens_details={"cached_tokens": 80},
    )
    provider_result = (
        [
            ChatCompletionChunk(
                id="chunk",
                model=model,
                object="chat.completion.chunk",
                created=0,
                choices=[],
                usage=usage,
            )
        ]
        if stream
        else mock_openai_response.model_copy(update={"model": model, "usage": usage})
    )
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=provider_result,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        result = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Hello"}],
            stream=stream,
            posthog_distinct_id="test-id",
        )
        if stream:
            list(result)

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_input_tokens"] == 100
    assert props["$ai_cache_read_input_tokens"] == 80
    assert props["$ai_cache_reporting_exclusive"] is False


@pytest.mark.parametrize("stream", [False, True])
def test_responses_cache_tokens_declare_inclusive_reporting(
    mock_client, mock_openai_response_with_responses_api, stream
):
    response = mock_openai_response_with_responses_api.model_copy(
        update={
            "usage": make_response_usage(
                input_tokens=100,
                output_tokens=10,
                total_tokens=110,
                cached_tokens=80,
            )
        }
    )
    provider_result = (
        [
            ResponseCompletedEvent(
                type="response.completed", sequence_number=0, response=response
            )
        ]
        if stream
        else response
    )
    with patch(
        "openai.resources.responses.Responses.create", return_value=provider_result
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        result = client.responses.create(
            model="anthropic/claude-sonnet-4.5",
            input="Hello",
            stream=stream,
            posthog_distinct_id="test-id",
        )
        if stream:
            list(result)

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_input_tokens"] == 100
    assert props["$ai_cache_read_input_tokens"] == 80
    assert props["$ai_cache_reporting_exclusive"] is False


def test_usage_without_cache_tokens_leaves_reporting_undeclared(
    mock_client, mock_openai_response
):
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_openai_response,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
        )

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert "$ai_cache_reporting_exclusive" not in props


def _capture_claude_chat(mock_client, mock_openai_response, usage, stream, **kwargs):
    model = "anthropic/claude-sonnet-4.5"
    provider_result = (
        [
            ChatCompletionChunk(
                id="chunk",
                model=model,
                object="chat.completion.chunk",
                created=0,
                choices=[],
                usage=usage,
            )
        ]
        if stream
        else mock_openai_response.model_copy(update={"model": model, "usage": usage})
    )
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=provider_result,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        result = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Hello"}],
            stream=stream,
            posthog_distinct_id="test-id",
            **kwargs,
        )
        if stream:
            list(result)
    return mock_client.capture_ai.call_args[1]["properties"]


@pytest.mark.parametrize("stream", [False, True])
def test_cache_write_tokens_alone_declare_inclusive_reporting(
    mock_client, mock_openai_response, stream
):
    usage = CompletionUsage(
        prompt_tokens=100,
        completion_tokens=10,
        total_tokens=110,
        prompt_tokens_details={"cached_tokens": 0, "cache_write_tokens": 60},
    )

    props = _capture_claude_chat(mock_client, mock_openai_response, usage, stream)

    assert props["$ai_cache_creation_input_tokens"] == 60
    assert props["$ai_cache_reporting_exclusive"] is False


@pytest.mark.parametrize("stream", [False, True])
def test_caller_cache_reporting_declaration_wins(
    mock_client, mock_openai_response, stream
):
    usage = CompletionUsage(
        prompt_tokens=100,
        completion_tokens=10,
        total_tokens=110,
        prompt_tokens_details={"cached_tokens": 80},
    )

    props = _capture_claude_chat(
        mock_client,
        mock_openai_response,
        usage,
        stream,
        posthog_properties={"$ai_cache_reporting_exclusive": True},
    )

    assert props["$ai_cache_reporting_exclusive"] is True


@pytest.mark.parametrize("stream", [False, True])
def test_caller_token_counts_leave_cache_reporting_undeclared(
    mock_client, mock_openai_response, stream
):
    # A caller passing its own (here exclusive) counts reports them in a
    # convention the SDK doesn't know, so the SDK must not declare one.
    usage = CompletionUsage(
        prompt_tokens=100,
        completion_tokens=10,
        total_tokens=110,
        prompt_tokens_details={"cached_tokens": 80},
    )

    props = _capture_claude_chat(
        mock_client,
        mock_openai_response,
        usage,
        stream,
        posthog_properties={
            "$ai_input_tokens": 20,
            "$ai_cache_read_input_tokens": 80,
        },
    )

    assert props["$ai_input_tokens"] == 20
    assert "$ai_cache_reporting_exclusive" not in props


async def _capture_claude_chat_async(
    mock_client, mock_openai_response, usage, stream, **kwargs
):
    model = "anthropic/claude-sonnet-4.5"

    async def mock_create(self, **create_kwargs):
        if not stream:
            return mock_openai_response.model_copy(
                update={"model": model, "usage": usage}
            )

        async def chunk_iterable():
            yield ChatCompletionChunk(
                id="chunk",
                model=model,
                object="chat.completion.chunk",
                created=0,
                choices=[],
                usage=usage,
            )

        return chunk_iterable()

    with patch(
        "openai.resources.chat.completions.AsyncCompletions.create", new=mock_create
    ):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)
        result = await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Hello"}],
            stream=stream,
            posthog_distinct_id="test-id",
            **kwargs,
        )
        if stream:
            async for _ in result:
                pass
    return mock_client.capture_ai.call_args[1]["properties"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_async_chat_cache_tokens_declare_inclusive_reporting(
    mock_client, mock_openai_response, stream
):
    usage = CompletionUsage(
        prompt_tokens=100,
        completion_tokens=10,
        total_tokens=110,
        prompt_tokens_details={"cached_tokens": 80},
    )

    props = await _capture_claude_chat_async(
        mock_client, mock_openai_response, usage, stream
    )

    assert props["$ai_input_tokens"] == 100
    assert props["$ai_cache_read_input_tokens"] == 80
    assert props["$ai_cache_reporting_exclusive"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_async_caller_token_counts_leave_cache_reporting_undeclared(
    mock_client, mock_openai_response, stream
):
    usage = CompletionUsage(
        prompt_tokens=100,
        completion_tokens=10,
        total_tokens=110,
        prompt_tokens_details={"cached_tokens": 80},
    )

    props = await _capture_claude_chat_async(
        mock_client,
        mock_openai_response,
        usage,
        stream,
        posthog_properties={
            "$ai_input_tokens": 20,
            "$ai_cache_read_input_tokens": 80,
        },
    )

    assert props["$ai_input_tokens"] == 20
    assert "$ai_cache_reporting_exclusive" not in props


def test_null_token_details_do_not_crash(
    mock_client, mock_openai_response_with_null_token_details
):
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_openai_response_with_null_token_details,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
        )

        assert response == mock_openai_response_with_null_token_details
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        assert props["$ai_input_tokens"] == 20
        assert props["$ai_output_tokens"] == 10
        assert "$ai_cache_read_input_tokens" not in props
        assert "$ai_reasoning_tokens" not in props


def _chat_error_body(**fields):
    # Built like the SDK builds it from an HTTP 200 body that holds only an error.
    return ChatCompletion.construct(
        error={"code": 502, "message": "Provider returned error"}, **fields
    )


_NULL_CHOICES_BODIES = [
    pytest.param({}, None, id="error_only"),
    pytest.param(
        {"usage": {"prompt_tokens": 20, "completion_tokens": 0, "total_tokens": 20}},
        20,
        id="error_with_usage",
    ),
]


@pytest.mark.parametrize("fields, input_tokens", _NULL_CHOICES_BODIES)
def test_null_choices_do_not_crash(mock_client, fields, input_tokens):
    body = _chat_error_body(choices=None, **fields)
    with patch(
        "openai.resources.chat.completions.Completions.create", return_value=body
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
        )

    assert response is body
    assert mock_client.capture_ai.call_count == 1
    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_output_choices"] == []
    assert props.get("$ai_input_tokens") == input_tokens


@pytest.mark.asyncio
@pytest.mark.parametrize("fields, input_tokens", _NULL_CHOICES_BODIES)
async def test_null_choices_do_not_crash_async(mock_client, fields, input_tokens):
    body = _chat_error_body(choices=None, **fields)
    with patch(
        "openai.resources.chat.completions.AsyncCompletions.create",
        new=AsyncMock(return_value=body),
    ):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)
        response = await client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
        )

    assert response is body
    assert mock_client.capture_ai.call_count == 1
    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_output_choices"] == []
    assert props.get("$ai_input_tokens") == input_tokens


def test_null_choices_on_a_stream_chunk_do_not_crash(mock_client):
    chunks = [
        ChatCompletionChunk(
            id="chunk1",
            model="gpt-4",
            object="chat.completion.chunk",
            created=1,
            choices=[
                ChoiceChunk(
                    index=0, delta=ChoiceDelta(content="Hello"), finish_reason="stop"
                )
            ],
        ),
        ChatCompletionChunk.construct(
            choices=None,
            usage={"prompt_tokens": 20, "completion_tokens": 1, "total_tokens": 21},
        ),
    ]
    with patch(
        "openai.resources.chat.completions.Completions.create", return_value=chunks
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        received = list(
            client.chat.completions.create(
                model="gpt-4",
                messages=[{"role": "user", "content": "Hello"}],
                stream=True,
                posthog_distinct_id="test-id",
            )
        )

    assert received == chunks
    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_output_choices"] == [
        {"role": "assistant", "content": [{"type": "text", "text": "Hello"}]}
    ]
    assert props["$ai_input_tokens"] == 20
    assert "$ai_is_error" not in props


def test_null_responses_output_does_not_crash(mock_client):
    body = Response.construct(
        status="failed",
        output=None,
        usage={"input_tokens": 20, "output_tokens": 0, "total_tokens": 20},
    )
    with patch("openai.resources.responses.Responses.create", return_value=body):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.responses.create(
            model="gpt-4", input="Hello", posthog_distinct_id="test-id"
        )

    assert response is body
    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_output_choices"] == []
    assert props["$ai_input_tokens"] == 20
    assert props["$ai_stop_reason"] == "failed"


def test_null_responses_output_on_a_stream_event_does_not_crash(mock_client):
    event = ResponseFailedEvent.construct(
        type="response.failed",
        sequence_number=1,
        response=Response.construct(
            status="failed",
            output=None,
            error={"code": "server_error", "message": "Upstream failed"},
            usage={"input_tokens": 20, "output_tokens": 0, "total_tokens": 20},
        ),
    )
    with patch("openai.resources.responses.Responses.create", return_value=[event]):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        received = list(
            client.responses.create(
                model="gpt-4",
                input="Hello",
                stream=True,
                posthog_distinct_id="test-id",
            )
        )

    assert received == [event]
    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_output_choices"] == []
    assert props["$ai_input_tokens"] == 20
    assert props["$ai_stop_reason"] == "failed"
    assert props["$ai_is_error"] is True
    assert props["$ai_error"] == "Upstream failed"


def test_tool_calls(mock_client, mock_openai_response_with_tool_calls):
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_openai_response_with_tool_calls,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.chat.completions.create(
            model="gpt-4",
            messages=[
                {"role": "user", "content": "What's the weather in San Francisco?"}
            ],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "Get weather",
                        "parameters": {},
                    },
                }
            ],
            posthog_distinct_id="test-id",
        )

        assert response == mock_openai_response_with_tool_calls
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        assert call_args["distinct_id"] == "test-id"
        assert call_args["event"] == "$ai_generation"
        assert props["$ai_provider"] == "openai"
        assert props["$ai_model"] == "gpt-4"
        assert props["$ai_input"] == [
            {"role": "user", "content": "What's the weather in San Francisco?"}
        ]
        assert props["$ai_output_choices"] == [
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "I'll check the weather for you."},
                    {"type": "text", "text": " Let me look that up."},
                    {
                        "type": "function",
                        "id": "call_abc123",
                        "function": {
                            "name": "get_weather",
                            "arguments": '{"location": "San Francisco", "unit": "celsius"}',
                        },
                    },
                ],
            }
        ]

        # Check that defined tools are properly captured in $ai_tools
        assert "$ai_tools" in props
        defined_tools = props["$ai_tools"]
        assert len(defined_tools) == 1

        # Verify the defined tool details
        defined_tool = defined_tools[0]
        assert defined_tool["type"] == "function"
        assert defined_tool["function"]["name"] == "get_weather"
        assert defined_tool["function"]["description"] == "Get weather"
        assert defined_tool["function"]["parameters"] == {}

        # Check token usage
        assert props["$ai_input_tokens"] == 20
        assert props["$ai_output_tokens"] == 15
        assert props["$ai_http_status"] == 200


def test_tool_calls_only_no_content(mock_client, mock_openai_response_tool_calls_only):
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_openai_response_tool_calls_only,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Get weather for New York"}],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "Get weather",
                        "parameters": {},
                    },
                }
            ],
            posthog_distinct_id="test-id",
        )

        assert response == mock_openai_response_tool_calls_only
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        assert call_args["distinct_id"] == "test-id"
        assert call_args["event"] == "$ai_generation"
        assert props["$ai_provider"] == "openai"
        assert props["$ai_model"] == "gpt-4"
        assert props["$ai_output_choices"] == [
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "function",
                        "id": "call_def456",
                        "function": {
                            "name": "get_weather",
                            "arguments": '{"location": "New York"}',
                        },
                    }
                ],
            }
        ]

        # Check token usage
        assert props["$ai_input_tokens"] == 25
        assert props["$ai_output_tokens"] == 10
        assert props["$ai_http_status"] == 200


@pytest.mark.parametrize("is_async", [False, True])
async def test_custom_tool_calls_are_captured(mock_client, is_async):
    """A custom tool call has `custom` instead of `function`. The wrapped call
    must return the completion and capture it, not raise AttributeError."""
    completion = ChatCompletion.model_validate(
        {
            "id": "test",
            "model": "gpt-5",
            "object": "chat.completion",
            "created": 0,
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_fn",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"location": "New York"}',
                                },
                            },
                            {
                                "id": "call_custom",
                                "type": "custom",
                                "custom": {"name": "code_exec", "input": "print(1)"},
                            },
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 25, "completion_tokens": 10, "total_tokens": 35},
        }
    )
    kwargs = dict(
        model="gpt-5",
        messages=[{"role": "user", "content": "Run it"}],
        tools=[{"type": "custom", "custom": {"name": "code_exec"}}],
        posthog_distinct_id="test-id",
    )

    if is_async:
        with patch(
            "openai.resources.chat.completions.AsyncCompletions.create",
            new_callable=AsyncMock,
            return_value=completion,
        ):
            client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)
            response = await client.chat.completions.create(**kwargs)
    else:
        with patch(
            "openai.resources.chat.completions.Completions.create",
            return_value=completion,
        ):
            client = OpenAI(api_key="test-key", posthog_client=mock_client)
            response = client.chat.completions.create(**kwargs)

    assert response == completion
    assert mock_client.capture_ai.call_count == 1
    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_output_choices"] == [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "function",
                    "id": "call_fn",
                    "function": {
                        "name": "get_weather",
                        "arguments": '{"location": "New York"}',
                    },
                },
                {
                    "type": "function",
                    "id": "call_custom",
                    "function": {"name": "code_exec", "arguments": "print(1)"},
                },
            ],
        }
    ]


@pytest.mark.parametrize("is_async", [False, True])
async def test_streamed_custom_tool_calls_are_captured(mock_client, is_async):
    """A streamed custom tool call sends its name and input in `custom`, not
    `function`. It must be captured like the non-streamed one."""
    from openai._models import construct_type

    def chunk(delta, finish_reason=None):
        # The SDK builds stream chunks with construct_type, which keeps the
        # `custom` field and `type: "custom"` its delta types don't declare.
        return construct_type(
            type_=ChatCompletionChunk,
            value={
                "id": "test",
                "model": "gpt-5",
                "object": "chat.completion.chunk",
                "created": 0,
                "choices": [
                    {"index": 0, "delta": delta, "finish_reason": finish_reason}
                ],
            },
        )

    chunks = [
        chunk(
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_fn",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": ""},
                    }
                ],
            }
        ),
        chunk(
            {
                "tool_calls": [
                    {"index": 0, "function": {"arguments": '{"location": "NY"}'}}
                ]
            }
        ),
        chunk(
            {
                "tool_calls": [
                    {
                        "index": 1,
                        "id": "call_custom",
                        "type": "custom",
                        "custom": {"name": "code_exec", "input": ""},
                    }
                ]
            }
        ),
        chunk({"tool_calls": [{"index": 1, "custom": {"input": "print("}}]}),
        chunk({"tool_calls": [{"index": 1, "custom": {"input": "1)"}}]}),
        chunk({}, finish_reason="tool_calls"),
    ]

    kwargs = dict(
        model="gpt-5",
        messages=[{"role": "user", "content": "Run it"}],
        tools=[{"type": "custom", "custom": {"name": "code_exec"}}],
        stream=True,
        posthog_distinct_id="test-id",
    )

    if is_async:

        async def mock_create(self, **kwargs):
            return RecordingAsyncStream(chunks)

        with patch(
            "openai.resources.chat.completions.AsyncCompletions.create",
            new=mock_create,
        ):
            client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)
            async for _ in await client.chat.completions.create(**kwargs):
                pass
    else:
        with patch(
            "openai.resources.chat.completions.Completions.create",
            return_value=chunks,
        ):
            client = OpenAI(api_key="test-key", posthog_client=mock_client)
            list(client.chat.completions.create(**kwargs))

    assert mock_client.capture_ai.call_count == 1
    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_output_choices"] == [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "function",
                    "id": "call_fn",
                    "function": {
                        "name": "get_weather",
                        "arguments": '{"location": "NY"}',
                    },
                },
                {
                    "type": "function",
                    "id": "call_custom",
                    "function": {"name": "code_exec", "arguments": "print(1)"},
                },
            ],
        }
    ]


def test_responses_api_tool_calls(mock_client, mock_responses_api_with_tool_calls):
    with patch(
        "openai.resources.responses.Responses.create",
        return_value=mock_responses_api_with_tool_calls,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.responses.create(
            model="gpt-4o-mini",
            input=[{"role": "user", "content": "What's the weather in Chicago?"}],
            tools=[
                {
                    "name": "get_weather",
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "Get weather",
                        "parameters": {},
                    },
                }
            ],
            posthog_distinct_id="test-id",
        )

        assert response == mock_responses_api_with_tool_calls
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        assert call_args["distinct_id"] == "test-id"
        assert call_args["event"] == "$ai_generation"
        assert props["$ai_provider"] == "openai"
        assert props["$ai_model"] == "gpt-4o-mini"
        assert props["$ai_output_choices"] == [
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "I'll help you with the weather."},
                    {"type": "text", "text": " Let me check that for you."},
                    {
                        "type": "function",
                        "id": "call_xyz789",
                        "function": {
                            "name": "get_weather",
                            "arguments": '{"location": "Chicago"}',
                        },
                    },
                ],
            }
        ]

        # Check token usage
        assert props["$ai_input_tokens"] == 30
        assert props["$ai_output_tokens"] == 20
        assert props["$ai_http_status"] == 200


def test_client_without_capture_ai_still_returns_the_provider_response(
    mock_openai_response, caplog
):
    ph_client = MagicMock(spec=["capture", "privacy_mode"])
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_openai_response,
    ):
        with caplog.at_level(logging.ERROR, logger="posthog"):
            client = OpenAI(api_key="test-key", posthog_client=ph_client)
        response = client.chat.completions.create(
            model="gpt-4", messages=[{"role": "user", "content": "Hello"}]
        )

    assert response == mock_openai_response
    assert "capture_ai" in caplog.text
    ph_client.capture.assert_not_called()


def test_streaming_with_tool_calls(mock_client, streaming_tool_call_chunks):
    # Mock the create method to return our chunks
    with patch("openai.resources.chat.completions.Completions.create") as mock_create:
        # Set up the mock to return our chunks when iterated
        mock_create.return_value = streaming_tool_call_chunks

        client = OpenAI(api_key="test-key", posthog_client=mock_client)

        # Call the streaming method
        response_generator = client.chat.completions.create(
            model="gpt-4",
            messages=[
                {"role": "user", "content": "What's the weather in San Francisco?"}
            ],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "Get weather",
                        "parameters": {},
                    },
                }
            ],
            stream=True,
            posthog_distinct_id="test-id",
        )

        # Consume the generator to trigger the event capture
        chunks = list(response_generator)

        # Verify the chunks were returned correctly
        assert len(chunks) == 4
        assert chunks == streaming_tool_call_chunks

        # Verify the capture was called with the right arguments
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        assert call_args["distinct_id"] == "test-id"
        assert call_args["event"] == "$ai_generation"
        assert props["$ai_provider"] == "openai"
        assert props["$ai_model"] == "gpt-4"

        # Check that defined tools are properly captured in $ai_tools
        assert "$ai_tools" in props
        defined_tools = props["$ai_tools"]
        assert len(defined_tools) == 1

        # Verify the defined tool details
        defined_tool = defined_tools[0]
        assert defined_tool["type"] == "function"
        assert defined_tool["function"]["name"] == "get_weather"
        assert defined_tool["function"]["description"] == "Get weather"
        assert defined_tool["function"]["parameters"] == {}

        # Check that both text content and tool calls were accumulated
        output_content = props["$ai_output_choices"][0]["content"]

        # Find text content and tool call in the output
        text_content = None
        tool_call_content = None
        for item in output_content:
            if item["type"] == "text":
                text_content = item
            elif item["type"] == "function":
                tool_call_content = item

        # Verify text content
        assert text_content is not None
        assert text_content["text"] == "The weather in San Francisco is 15°C."

        # Verify tool call was captured
        assert tool_call_content is not None
        assert tool_call_content["id"] == "call_abc123"
        assert tool_call_content["function"]["name"] == "get_weather"
        assert (
            tool_call_content["function"]["arguments"]
            == '{"location": "San Francisco", "unit": "celsius"}'
        )

        # Check token usage
        assert props["$ai_input_tokens"] == 20
        assert props["$ai_output_tokens"] == 15

        # Verify raw usage is captured in streaming mode
        assert "$ai_usage" in props
        assert props["$ai_usage"] is not None
        # Verify it's JSON-serializable
        json.dumps(props["$ai_usage"])
        # Verify it has expected structure (merged from chunks)
        assert isinstance(props["$ai_usage"], dict)
        assert "prompt_tokens" in props["$ai_usage"]
        assert "completion_tokens" in props["$ai_usage"]


# test responses api
def test_responses_api(mock_client, mock_openai_response_with_responses_api):
    with patch(
        "openai.resources.responses.Responses.create",
        return_value=mock_openai_response_with_responses_api,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.responses.create(
            model="gpt-4o-mini",
            input="Hello",
            posthog_distinct_id="test-id",
            posthog_properties={"foo": "bar"},
        )
        assert response == mock_openai_response_with_responses_api
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        assert call_args["distinct_id"] == "test-id"
        assert call_args["event"] == "$ai_generation"
        assert props["$ai_provider"] == "openai"
        assert props["$ai_model"] == "gpt-4o-mini"
        assert props["$ai_input"] == [{"role": "user", "content": "Hello"}]
        assert props["$ai_output_choices"] == [
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "Test response"}],
            }
        ]
        assert props["$ai_input_tokens"] == 10
        assert props["$ai_output_tokens"] == 10
        assert props["$ai_reasoning_tokens"] == 15
        assert props["$ai_http_status"] == 200
        assert props["foo"] == "bar"
        assert props["$ai_stop_reason"] == "completed"
        assert isinstance(props["$ai_latency"], float)


def test_responses_parse(mock_client, mock_parsed_response):
    with patch(
        "openai.resources.responses.Responses.parse",
        return_value=mock_parsed_response,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.responses.parse(
            model="gpt-4o-2024-08-06",
            input=[
                {"role": "system", "content": "Extract the event information."},
                {
                    "role": "user",
                    "content": "Alice and Bob are going to a science fair on Friday.",
                },
            ],
            text={
                "format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "event",
                        "schema": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "date": {"type": "string"},
                                "participants": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                            },
                            "required": ["name", "date", "participants"],
                        },
                    },
                }
            },
            posthog_distinct_id="test-id",
            posthog_properties={"foo": "bar"},
        )

        assert response == mock_parsed_response
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        assert call_args["distinct_id"] == "test-id"
        assert call_args["event"] == "$ai_generation"
        assert props["$ai_provider"] == "openai"
        assert props["$ai_model"] == "gpt-4o-2024-08-06"
        assert props["$ai_input"] == [
            {"role": "system", "content": "Extract the event information."},
            {
                "role": "user",
                "content": "Alice and Bob are going to a science fair on Friday.",
            },
        ]
        assert props["$ai_output_choices"] == [
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": '{"name": "Science Fair", "date": "Friday", "participants": ["Alice", "Bob"]}',
                    }
                ],
            }
        ]
        assert props["$ai_input_tokens"] == 15
        assert props["$ai_output_tokens"] == 20
        assert props["$ai_reasoning_tokens"] == 5
        assert props["$ai_http_status"] == 200
        assert props["foo"] == "bar"
        assert isinstance(props["$ai_latency"], float)


def test_chat_completions_parse(mock_client, mock_openai_response):
    with patch(
        "openai.resources.chat.completions.Completions.parse",
        return_value=mock_openai_response,
    ) as mock_parse:
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.chat.completions.parse(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            response_format={"type": "json_object"},
            posthog_distinct_id="test-id",
            posthog_properties={"foo": "bar"},
        )

        assert response == mock_openai_response
        assert mock_parse.call_count == 1
        assert "posthog_distinct_id" not in mock_parse.call_args.kwargs
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        assert call_args["distinct_id"] == "test-id"
        assert call_args["event"] == "$ai_generation"
        assert props["$ai_provider"] == "openai"
        assert props["$ai_model"] == "gpt-4"
        assert props["$ai_input"] == [{"role": "user", "content": "Hello"}]
        assert props["$ai_output_choices"] == [
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "Test response"}],
            }
        ]
        assert props["$ai_input_tokens"] == 20
        assert props["$ai_output_tokens"] == 10
        assert props["foo"] == "bar"
        assert isinstance(props["$ai_latency"], float)


@pytest.mark.asyncio
async def test_async_chat_completions_parse(mock_client, mock_openai_response):
    mock_parse = AsyncMock(return_value=mock_openai_response)

    with patch(
        "openai.resources.chat.completions.AsyncCompletions.parse", new=mock_parse
    ):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)
        response = await client.chat.completions.parse(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            response_format={"type": "json_object"},
            posthog_distinct_id="test-id",
            posthog_properties={"foo": "bar"},
        )

        assert response == mock_openai_response
        mock_parse.assert_awaited_once()
        assert "posthog_distinct_id" not in mock_parse.call_args.kwargs
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        assert call_args["distinct_id"] == "test-id"
        assert call_args["event"] == "$ai_generation"
        assert props["$ai_provider"] == "openai"
        assert props["$ai_model"] == "gpt-4"
        assert props["$ai_input"] == [{"role": "user", "content": "Hello"}]
        assert props["$ai_output_choices"] == [
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "Test response"}],
            }
        ]
        assert props["$ai_input_tokens"] == 20
        assert props["$ai_output_tokens"] == 10
        assert props["foo"] == "bar"
        assert isinstance(props["$ai_latency"], float)


@pytest.mark.parametrize(
    "client_factory, wrapper_accessor, wrapper_name",
    [
        (OpenAI, lambda client: client.responses, "WrappedResponses"),
        (OpenAI, lambda client: client.chat, "WrappedChat"),
        (OpenAI, lambda client: client.chat.completions, "WrappedCompletions"),
        (OpenAI, lambda client: client.embeddings, "WrappedEmbeddings"),
        (OpenAI, lambda client: client.beta, "WrappedBeta"),
        (OpenAI, lambda client: client.beta.chat, "WrappedBetaChat"),
        (
            OpenAI,
            lambda client: client.beta.chat.completions,
            "WrappedBetaCompletions",
        ),
        (AsyncOpenAI, lambda client: client.responses, "WrappedResponses"),
        (AsyncOpenAI, lambda client: client.chat, "WrappedChat"),
        (AsyncOpenAI, lambda client: client.chat.completions, "WrappedCompletions"),
        (AsyncOpenAI, lambda client: client.embeddings, "WrappedEmbeddings"),
        (AsyncOpenAI, lambda client: client.beta, "WrappedBeta"),
        (AsyncOpenAI, lambda client: client.beta.chat, "WrappedBetaChat"),
        (
            AsyncOpenAI,
            lambda client: client.beta.chat.completions,
            "WrappedBetaCompletions",
        ),
    ],
)
def test_fallback_logs_warning(
    mock_client, caplog, client_factory, wrapper_accessor, wrapper_name
):
    reset_fallback_warnings()
    caplog.clear()
    client = client_factory(api_key="test-key", posthog_client=mock_client)
    wrapper = wrapper_accessor(client)

    with caplog.at_level(logging.WARNING, logger="posthog"):
        with pytest.raises(AttributeError):
            wrapper.posthog_unwrapped_test_attribute

    assert "Falling back to unwrapped OpenAI API" in caplog.text
    assert f"{wrapper_name}.posthog_unwrapped_test_attribute" in caplog.text


def test_responses_api_streaming_with_tokens(mock_client):
    """Test that Responses API streaming properly captures token usage from response.usage."""
    from unittest.mock import MagicMock

    # Create mock response chunks with usage data in the correct location
    chunks = []

    # First chunk - just content, no usage
    chunk1 = MagicMock()
    chunk1.type = "response.text.delta"
    chunk1.text = "Test "
    chunks.append(chunk1)

    # Second chunk - more content
    chunk2 = MagicMock()
    chunk2.type = "response.text.delta"
    chunk2.text = "response"
    chunks.append(chunk2)

    # Final chunk - completed event with usage in response.usage
    chunk3 = MagicMock()
    chunk3.type = "response.completed"
    chunk3.response = MagicMock()
    chunk3.response.usage = make_response_usage(
        input_tokens=25,
        output_tokens=30,
        total_tokens=55,
    )
    chunk3.response.output = ["Test response"]
    chunks.append(chunk3)

    captured_kwargs = {}

    def mock_streaming_response(**kwargs):
        # Capture the kwargs to verify stream_options was NOT added
        captured_kwargs.update(kwargs)
        return iter(chunks)

    with patch(
        "openai.resources.responses.Responses.create",
        side_effect=mock_streaming_response,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)

        # Consume the streaming response
        response = client.responses.create(
            model="gpt-4o-mini",
            input=[{"role": "user", "content": "Test message"}],
            stream=True,
            posthog_distinct_id="test-id",
            posthog_properties={"test": "streaming"},
        )

        # Consume all chunks
        list(response)

        # Verify stream_options was NOT added (Responses API doesn't support it)
        assert "stream_options" not in captured_kwargs

        # Verify capture was called
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        # Verify tokens are captured correctly from response.usage (not 0)
        assert call_args["distinct_id"] == "test-id"
        assert call_args["event"] == "$ai_generation"
        assert props["$ai_provider"] == "openai"
        assert props["$ai_model"] == "gpt-4o-mini"
        assert props["$ai_input_tokens"] == 25  # Should not be 0
        assert props["$ai_output_tokens"] == 30  # Should not be 0
        assert props["test"] == "streaming"
        assert isinstance(props["$ai_latency"], float)


@pytest.mark.asyncio
async def test_async_chat_streaming_with_tool_calls(
    mock_client, streaming_tool_call_chunks
):
    captured_kwargs = {}

    async def mock_create(self, **kwargs):
        captured_kwargs["kwargs"] = kwargs

        async def chunk_iterable():
            for chunk in streaming_tool_call_chunks:
                yield chunk

        return chunk_iterable()

    with patch(
        "openai.resources.chat.completions.AsyncCompletions.create", new=mock_create
    ):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)

        response_stream = await client.chat.completions.create(
            model="gpt-4",
            messages=[
                {"role": "user", "content": "What's the weather in San Francisco?"}
            ],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "Get weather",
                        "parameters": {},
                    },
                }
            ],
            stream=True,
            posthog_distinct_id="test-id",
        )

        chunks = []
        async for chunk in response_stream:
            chunks.append(chunk)

    kwargs = captured_kwargs["kwargs"]
    assert kwargs["stream_options"]["include_usage"] is True

    assert len(chunks) == len(streaming_tool_call_chunks)
    assert chunks == streaming_tool_call_chunks

    assert mock_client.capture_ai.call_count == 1
    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    assert call_args["distinct_id"] == "test-id"
    assert call_args["event"] == "$ai_generation"
    assert props["$ai_provider"] == "openai"
    assert props["$ai_model"] == "gpt-4"
    assert props["$ai_output_tokens"] == 15
    assert props["$ai_input_tokens"] == 20
    assert isinstance(props["$ai_latency"], float)


@pytest.mark.asyncio
async def test_async_responses_streaming_with_tokens(mock_client):
    from unittest.mock import MagicMock

    chunks = []

    chunk1 = MagicMock()
    chunk1.type = "response.text.delta"
    chunk1.text = "Test "
    chunks.append(chunk1)

    chunk2 = MagicMock()
    chunk2.type = "response.text.delta"
    chunk2.text = "response"
    chunks.append(chunk2)

    chunk3 = MagicMock()
    chunk3.type = "response.completed"
    chunk3.response = MagicMock()
    chunk3.response.usage = make_response_usage(
        input_tokens=25,
        output_tokens=30,
        total_tokens=55,
    )
    chunk3.response.output = ["Test response"]
    chunks.append(chunk3)

    captured_kwargs = {}

    async def mock_create(self, **kwargs):
        captured_kwargs["kwargs"] = kwargs

        async def chunk_iterable():
            for chunk in chunks:
                yield chunk

        return chunk_iterable()

    with patch("openai.resources.responses.AsyncResponses.create", new=mock_create):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)

        response_stream = await client.responses.create(
            model="gpt-4o-mini",
            input=[{"role": "user", "content": "Test message"}],
            stream=True,
            posthog_distinct_id="test-id",
            posthog_properties={"test": "streaming"},
        )

        async for _ in response_stream:
            pass

    kwargs = captured_kwargs["kwargs"]
    assert "stream_options" not in kwargs

    assert mock_client.capture_ai.call_count == 1
    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    assert call_args["distinct_id"] == "test-id"
    assert call_args["event"] == "$ai_generation"
    assert props["$ai_provider"] == "openai"
    assert props["$ai_model"] == "gpt-4o-mini"
    assert props["$ai_input_tokens"] == 25
    assert props["$ai_output_tokens"] == 30
    assert props["test"] == "streaming"
    assert isinstance(props["$ai_latency"], float)


@pytest.mark.asyncio
async def test_async_embeddings_error(mock_client):
    mock_create = AsyncMock(side_effect=Exception("Test error"))

    with patch("openai.resources.embeddings.AsyncEmbeddings.create", new=mock_create):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)
        with pytest.raises(Exception, match="Test error"):
            await client.embeddings.create(
                model="text-embedding-3-small",
                input="Hello world",
                posthog_distinct_id="test-id",
            )

    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]
    assert call_args["event"] == "$ai_embedding"
    assert props["$ai_is_error"] is True
    assert props["$ai_error"] == "Test error"
    assert props["$ai_http_status"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_options", [None, NOT_GIVEN, {"foo": "bar"}])
async def test_async_streaming_stream_options_are_not_mutated(
    mock_client, streaming_tool_call_chunks, stream_options
):
    captured = {}

    async def mock_create(self, **kwargs):
        captured["kwargs"] = kwargs

        async def chunk_iterable():
            for chunk in streaming_tool_call_chunks:
                yield chunk

        return chunk_iterable()

    with patch(
        "openai.resources.chat.completions.AsyncCompletions.create", new=mock_create
    ):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)
        stream = await client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            stream=True,
            stream_options=stream_options,
        )
        async for _ in stream:
            pass

    sent = captured["kwargs"]["stream_options"]
    assert sent["include_usage"] is True
    if isinstance(stream_options, dict):
        assert sent == {"foo": "bar", "include_usage": True}
        assert stream_options == {"foo": "bar"}


@pytest.mark.asyncio
async def test_async_embeddings_create(mock_client, mock_embedding_response):
    mock_create = AsyncMock(return_value=mock_embedding_response)

    with patch("openai.resources.embeddings.AsyncEmbeddings.create", new=mock_create):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)

        response = await client.embeddings.create(
            model="text-embedding-3-small",
            input="Hello world",
            posthog_distinct_id="test-id",
            posthog_properties={"foo": "bar"},
        )

    assert response == mock_embedding_response
    assert mock_create.await_count == 1
    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    assert call_args["distinct_id"] == "test-id"
    assert call_args["event"] == "$ai_embedding"
    assert props["$ai_provider"] == "openai"
    assert props["$ai_model"] == "text-embedding-3-small"
    assert props["foo"] == "bar"
    assert isinstance(props["$ai_latency"], float)


def test_tool_definition(mock_client, mock_openai_response):
    """Test that tools defined in the create function are captured in $ai_tools property"""
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_openai_response,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)

        # Define tools to be passed to the create function
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get the current weather for a specific location",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "location": {
                                "type": "string",
                                "description": "The city or location name to get weather for",
                            }
                        },
                        "required": ["location"],
                    },
                },
            }
        ]

        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hey"}],
            tools=tools,
            posthog_distinct_id="test-id",
            posthog_properties={"foo": "bar"},
        )

        assert response == mock_openai_response
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        assert call_args["distinct_id"] == "test-id"
        assert call_args["event"] == "$ai_generation"
        assert props["$ai_provider"] == "openai"
        assert props["$ai_model"] == "gpt-4o-mini"
        assert props["$ai_input"] == [{"role": "user", "content": "hey"}]
        assert props["$ai_output_choices"] == [
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "Test response"}],
            }
        ]
        assert props["$ai_input_tokens"] == 20
        assert props["$ai_output_tokens"] == 10
        assert props["$ai_http_status"] == 200
        assert props["foo"] == "bar"
        assert isinstance(props["$ai_latency"], float)
        # Verify that tools are captured in the $ai_tools property
        assert props["$ai_tools"] == tools


def test_web_search_perplexity_style(mock_client):
    """Test web search detection via annotations (Perplexity-style)."""

    class MockAnnotation:
        def __init__(self):
            self.type = "url_citation"

    class MockMessage:
        def __init__(self):
            self.role = "assistant"
            self.content = "Based on recent search results..."
            self.annotations = [MockAnnotation(), MockAnnotation()]

    class MockChoice:
        def __init__(self):
            self.message = MockMessage()

    class MockUsage:
        def __init__(self):
            self.prompt_tokens = 50
            self.completion_tokens = 30

    class MockResponseWithAnnotations:
        def __init__(self):
            self.choices = [MockChoice()]
            self.usage = MockUsage()
            self.model = "gpt-4-turbo"

    mock_response = MockResponseWithAnnotations()

    with patch("openai.resources.chat.Completions.create", return_value=mock_response):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.chat.completions.create(
            model="gpt-4-turbo",
            messages=[{"role": "user", "content": "What's happening in tech?"}],
            posthog_distinct_id="test-id",
        )

        assert response == mock_response
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        # Verify web search count is detected (binary detection)
        assert props["$ai_web_search_count"] == 1


def test_web_search_responses_api(mock_client):
    """Test exact web search count from Responses API."""

    class MockWebSearchItem:
        def __init__(self):
            self.type = "web_search_call"

    class MockMessageItem:
        def __init__(self):
            self.type = "message"
            self.role = "assistant"
            self.content = "Here are the results..."

    class MockUsage:
        def __init__(self):
            self.input_tokens = 100
            self.output_tokens = 75

    class MockResponsesAPIResponse:
        def __init__(self):
            self.output = [MockWebSearchItem(), MockWebSearchItem(), MockMessageItem()]
            self.usage = MockUsage()
            self.model = "gpt-4o"

    mock_response = MockResponsesAPIResponse()

    with patch(
        "openai.resources.responses.Responses.create", return_value=mock_response
    ):
        # Manually call the tracking since we're testing the converter logic
        from posthog.ai.utils import call_llm_and_track_usage

        def mock_create_call(**kwargs):
            return mock_response

        result = call_llm_and_track_usage(
            posthog_distinct_id="test-id",
            ph_client=mock_client,
            provider="openai",
            posthog_trace_id=None,
            posthog_properties=None,
            posthog_privacy_mode=False,
            posthog_groups=None,
            base_url="https://api.openai.com/v1",
            call_method=mock_create_call,
            model="gpt-4o",
            messages=[{"role": "user", "content": "Search query"}],
        )

        assert result == mock_response
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        # Verify exact web search count
        assert props["$ai_web_search_count"] == 2


@pytest.fixture
def streaming_web_search_chunks():
    """Streaming chunks with web search indicators (Perplexity-style)."""
    return [
        ChatCompletionChunk(
            id="chunk1",
            model="gpt-4",
            object="chat.completion.chunk",
            created=1234567890,
            choices=[
                ChoiceChunk(
                    index=0,
                    delta=ChoiceDelta(
                        role="assistant",
                        content="Based on my search, ",
                    ),
                    finish_reason=None,
                )
            ],
        ),
        ChatCompletionChunk(
            id="chunk2",
            model="gpt-4",
            object="chat.completion.chunk",
            created=1234567891,
            choices=[
                ChoiceChunk(
                    index=0,
                    delta=ChoiceDelta(
                        content="here are the latest news...",
                    ),
                    finish_reason=None,
                )
            ],
        ),
        ChatCompletionChunk(
            id="chunk3",
            model="gpt-4",
            object="chat.completion.chunk",
            created=1234567892,
            choices=[
                ChoiceChunk(
                    index=0,
                    delta=ChoiceDelta(),
                    finish_reason="stop",
                )
            ],
            usage=CompletionUsage(
                prompt_tokens=20,
                completion_tokens=15,
                total_tokens=35,
            ),
        ),
    ]


def test_streaming_with_web_search(mock_client, streaming_web_search_chunks):
    """Test that web search count is properly captured in streaming mode."""

    # Add citations attribute to the last chunk to indicate web search was used
    streaming_web_search_chunks[-1].citations = ["https://example.com/news"]

    with patch("openai.resources.chat.completions.Completions.create") as mock_create:
        mock_create.return_value = streaming_web_search_chunks

        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response_generator = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Search for recent news"}],
            stream=True,
            posthog_distinct_id="test-id",
        )

        # Consume the generator to trigger the event capture
        chunks = list(response_generator)

        # Verify the chunks were returned correctly
        assert len(chunks) == 3
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        # Verify web search count is captured (binary detection = 1)
        assert props["$ai_web_search_count"] == 1
        assert props["$ai_input_tokens"] == 20
        assert props["$ai_output_tokens"] == 15


def test_streaming_with_web_search_on_non_usage_chunk(
    mock_client, streaming_web_search_chunks
):
    """Test that web search count is captured even when citations appear on chunks without usage data."""

    # Add citations attribute to the FIRST chunk (which has no usage data)
    # This tests the fix for the bug where web search indicators on non-usage chunks were ignored
    streaming_web_search_chunks[0].citations = ["https://example.com/news"]

    with patch("openai.resources.chat.completions.Completions.create") as mock_create:
        mock_create.return_value = streaming_web_search_chunks

        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response_generator = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Search for recent news"}],
            stream=True,
            posthog_distinct_id="test-id",
        )

        # Consume the generator to trigger the event capture
        chunks = list(response_generator)

        # Verify the chunks were returned correctly
        assert len(chunks) == 3
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        # Verify web search count is captured even though citations were on first chunk
        assert props["$ai_web_search_count"] == 1
        assert props["$ai_input_tokens"] == 20
        assert props["$ai_output_tokens"] == 15


@pytest.mark.asyncio
async def test_async_chat_with_web_search(mock_client):
    """Test that web search count is properly tracked in async non-streaming mode."""

    # Create mock response with citations (Perplexity-style)
    mock_response = ChatCompletion(
        id="chatcmpl-test",
        model="gpt-4",
        object="chat.completion",
        created=1234567890,
        choices=[
            Choice(
                index=0,
                message=ChatCompletionMessage(
                    role="assistant",
                    content="Here are the search results...",
                ),
                finish_reason="stop",
            )
        ],
        usage=CompletionUsage(
            prompt_tokens=20,
            completion_tokens=15,
            total_tokens=35,
        ),
    )

    # Add citations attribute to indicate web search
    mock_response.citations = ["https://example.com/result1"]

    async def mock_create(self, **kwargs):
        return mock_response

    with patch(
        "openai.resources.chat.completions.AsyncCompletions.create", new=mock_create
    ):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)

        response = await client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Search for recent news"}],
            posthog_distinct_id="test-id",
        )

    assert response == mock_response
    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    # Verify web search count is captured (binary detection = 1)
    assert props["$ai_web_search_count"] == 1
    assert props["$ai_input_tokens"] == 20
    assert props["$ai_output_tokens"] == 15


@pytest.mark.asyncio
async def test_async_chat_streaming_with_web_search(
    mock_client, streaming_web_search_chunks
):
    """Test that web search count is properly captured in async streaming mode."""

    # Add citations attribute to the last chunk to indicate web search was used
    streaming_web_search_chunks[-1].citations = ["https://example.com/news"]

    captured_kwargs = {}

    async def mock_create(self, **kwargs):
        captured_kwargs["kwargs"] = kwargs

        async def chunk_iterable():
            for chunk in streaming_web_search_chunks:
                yield chunk

        return chunk_iterable()

    with patch(
        "openai.resources.chat.completions.AsyncCompletions.create", new=mock_create
    ):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)

        response_stream = await client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Search for recent news"}],
            stream=True,
            posthog_distinct_id="test-id",
        )

        chunks = []
        async for chunk in response_stream:
            chunks.append(chunk)

    # Verify the chunks were returned correctly
    assert len(chunks) == 3
    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    # Verify web search count is captured (binary detection = 1)
    assert props["$ai_web_search_count"] == 1
    assert props["$ai_input_tokens"] == 20
    assert props["$ai_output_tokens"] == 15


# Tests for model extraction fallback (stored prompts support)


def test_streaming_chat_extracts_model_from_chunk_when_not_in_kwargs(mock_client):
    """Test that model is extracted from streaming chunks when not provided in kwargs (stored prompts)."""

    # Create streaming chunks with model field but we won't pass model in kwargs
    chunks = [
        ChatCompletionChunk(
            id="chunk1",
            model="gpt-4o-stored-prompt",  # Model comes from response, not request
            object="chat.completion.chunk",
            created=1234567890,
            choices=[
                ChoiceChunk(
                    index=0,
                    delta=ChoiceDelta(role="assistant", content="Hello"),
                    finish_reason=None,
                )
            ],
        ),
        ChatCompletionChunk(
            id="chunk2",
            model="gpt-4o-stored-prompt",
            object="chat.completion.chunk",
            created=1234567891,
            choices=[
                ChoiceChunk(
                    index=0,
                    delta=ChoiceDelta(content=" world"),
                    finish_reason="stop",
                )
            ],
            usage=CompletionUsage(
                prompt_tokens=10,
                completion_tokens=5,
                total_tokens=15,
            ),
        ),
    ]

    with patch("openai.resources.chat.completions.Completions.create") as mock_create:
        mock_create.return_value = chunks

        client = OpenAI(api_key="test-key", posthog_client=mock_client)

        # Note: NOT passing model in kwargs - simulates stored prompt usage
        response_generator = client.chat.completions.create(
            messages=[{"role": "user", "content": "Hello"}],
            stream=True,
            posthog_distinct_id="test-id",
        )

        # Consume the generator
        list(response_generator)

        assert mock_client.capture_ai.call_count == 1
        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        # Model should be extracted from chunk, not kwargs
        assert props["$ai_model"] == "gpt-4o-stored-prompt"


def test_streaming_chat_keeps_n_choices_apart(mock_client):
    # With n=2 each chunk carries one choice's delta, named by its index.
    def chunk(index, content=None, finish_reason=None):
        return ChatCompletionChunk(
            id="chunk",
            model="gpt-4o-mini",
            object="chat.completion.chunk",
            created=1234567890,
            choices=[
                ChoiceChunk(
                    index=index,
                    delta=ChoiceDelta(content=content),
                    finish_reason=finish_reason,
                )
            ],
        )

    chunks = [
        chunk(0, "Hello"),
        chunk(1, "Bonjour"),
        chunk(0, " world"),
        chunk(1, " le monde"),
        chunk(1, finish_reason="length"),
        chunk(0, finish_reason="stop"),
    ]

    with patch("openai.resources.chat.completions.Completions.create") as mock_create:
        mock_create.return_value = chunks
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        list(
            client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": "Hello"}],
                n=2,
                stream=True,
                posthog_distinct_id="test-id",
            )
        )

    props = mock_client.capture_ai.call_args[1]["properties"]
    # The same shape a non-streamed n=2 completion is captured with.
    assert props["$ai_output_choices"] == [
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Hello world"},
                {"type": "text", "text": "Bonjour le monde"},
            ],
        }
    ]
    assert props["$ai_stop_reason"] == "stop"


def test_streaming_chat_prefers_kwargs_model_over_chunk_model(mock_client):
    """Test that model from kwargs takes precedence over model from chunk."""
    chunks = [
        ChatCompletionChunk(
            id="chunk1",
            model="gpt-4o-from-response",
            object="chat.completion.chunk",
            created=1234567890,
            choices=[
                ChoiceChunk(
                    index=0,
                    delta=ChoiceDelta(role="assistant", content="Hello"),
                    finish_reason="stop",
                )
            ],
            usage=CompletionUsage(
                prompt_tokens=10,
                completion_tokens=5,
                total_tokens=15,
            ),
        ),
    ]

    with patch("openai.resources.chat.completions.Completions.create") as mock_create:
        mock_create.return_value = chunks

        client = OpenAI(api_key="test-key", posthog_client=mock_client)

        response_generator = client.chat.completions.create(
            model="gpt-4o-from-kwargs",  # Explicitly passed model
            messages=[{"role": "user", "content": "Hello"}],
            stream=True,
            posthog_distinct_id="test-id",
        )

        list(response_generator)

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        # kwargs model should take precedence
        assert props["$ai_model"] == "gpt-4o-from-kwargs"


def test_streaming_responses_api_extracts_model_from_response_object(mock_client):
    """Test that Responses API streaming extracts model from chunk.response.model (stored prompts)."""
    from unittest.mock import MagicMock

    chunks = []

    # Content chunk
    chunk1 = MagicMock()
    chunk1.type = "response.text.delta"
    chunk1.text = "Test response"
    # No response attribute on content chunks
    del chunk1.response
    chunks.append(chunk1)

    # Final chunk with response object containing model
    chunk2 = MagicMock()
    chunk2.type = "response.completed"
    chunk2.response = MagicMock()
    chunk2.response.model = "gpt-4o-mini-stored"  # Model from stored prompt
    chunk2.response.usage = make_response_usage(
        input_tokens=20,
        output_tokens=10,
        total_tokens=30,
    )
    chunk2.response.output = ["Test response"]
    chunks.append(chunk2)

    with patch("openai.resources.responses.Responses.create") as mock_create:
        mock_create.return_value = iter(chunks)

        client = OpenAI(api_key="test-key", posthog_client=mock_client)

        # Note: NOT passing model - simulates stored prompt
        response_generator = client.responses.create(
            input=[{"role": "user", "content": "Hello"}],
            stream=True,
            posthog_distinct_id="test-id",
        )

        list(response_generator)

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        # Model should be extracted from chunk.response.model
        assert props["$ai_model"] == "gpt-4o-mini-stored"


def test_streaming_responses_api_captures_usage_and_output_when_incomplete(
    mock_client,
):
    """A stream cut short by max_output_tokens ends on response.incomplete, not
    response.completed. Its usage and partial output are still billed and must be
    captured."""
    from openai.types.responses import ResponseIncompleteEvent
    from openai.types.responses.response import IncompleteDetails

    incomplete_response = Response(
        id="resp_incomplete",
        model="gpt-4o-mini",
        object="response",
        created_at=1741476542,
        status="incomplete",
        error=None,
        incomplete_details=IncompleteDetails(reason="max_output_tokens"),
        instructions=None,
        max_output_tokens=16,
        tools=[],
        tool_choice="auto",
        output=[
            ResponseOutputMessage(
                id="msg_123",
                type="message",
                role="assistant",
                status="incomplete",
                content=[
                    ResponseOutputText(
                        type="output_text",
                        text="Once upon a time",
                        annotations=[],
                    )
                ],
            )
        ],
        parallel_tool_calls=True,
        previous_response_id=None,
        usage=make_response_usage(
            input_tokens=20,
            output_tokens=16,
            total_tokens=36,
        ),
        user=None,
        metadata={},
    )
    chunks = [
        ResponseIncompleteEvent(
            type="response.incomplete",
            sequence_number=1,
            response=incomplete_response,
        )
    ]

    with patch("openai.resources.responses.Responses.create") as mock_create:
        mock_create.return_value = iter(chunks)

        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response_generator = client.responses.create(
            model="gpt-4o-mini",
            input=[{"role": "user", "content": "Tell me a story"}],
            max_output_tokens=16,
            stream=True,
            posthog_distinct_id="test-id",
        )
        list(response_generator)

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_stop_reason"] == "max_output_tokens"
    assert props["$ai_input_tokens"] == 20
    assert props["$ai_output_tokens"] == 16
    assert props["$ai_output_choices"] == [
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "Once upon a time"}],
        }
    ]


def test_non_streaming_extracts_model_from_response(mock_client):
    """Test that non-streaming calls extract model from response when not in kwargs."""
    # Create a response with model but we won't pass model in kwargs
    mock_response = ChatCompletion(
        id="test",
        model="gpt-4o-stored-prompt",
        object="chat.completion",
        created=int(time.time()),
        choices=[
            Choice(
                finish_reason="stop",
                index=0,
                message=ChatCompletionMessage(
                    content="Test response",
                    role="assistant",
                ),
            )
        ],
        usage=CompletionUsage(
            completion_tokens=10,
            prompt_tokens=20,
            total_tokens=30,
        ),
    )

    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_response,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)

        # Note: NOT passing model in kwargs
        response = client.chat.completions.create(
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
        )

        assert response == mock_response
        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        # Model should be extracted from response.model
        assert props["$ai_model"] == "gpt-4o-stored-prompt"


def test_non_streaming_responses_api_extracts_model_from_response(mock_client):
    """Test that non-streaming Responses API extracts model from response when not in kwargs."""
    mock_response = Response(
        id="test",
        model="gpt-4o-mini-stored",
        object="response",
        created_at=1741476542,
        status="completed",
        error=None,
        incomplete_details=None,
        instructions=None,
        max_output_tokens=None,
        tools=[],
        tool_choice="auto",
        output=[
            ResponseOutputMessage(
                id="msg_123",
                type="message",
                role="assistant",
                status="completed",
                content=[
                    ResponseOutputText(
                        type="output_text",
                        text="Test response",
                        annotations=[],
                    )
                ],
            )
        ],
        parallel_tool_calls=True,
        previous_response_id=None,
        usage=make_response_usage(
            input_tokens=10,
            output_tokens=10,
            total_tokens=20,
        ),
        user=None,
        metadata={},
    )

    with patch(
        "openai.resources.responses.Responses.create",
        return_value=mock_response,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)

        # Note: NOT passing model in kwargs
        response = client.responses.create(
            input="Hello",
            posthog_distinct_id="test-id",
        )

        assert response == mock_response
        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        # Model should be extracted from response.model
        assert props["$ai_model"] == "gpt-4o-mini-stored"


def test_non_streaming_returns_none_when_no_model(mock_client):
    """Test that non-streaming returns None (not 'unknown') when model is not available anywhere."""
    # Create a response without model attribute using real OpenAI types
    mock_response = ChatCompletion(
        id="test",
        model="",  # Will be removed below
        object="chat.completion",
        created=int(time.time()),
        choices=[
            Choice(
                finish_reason="stop",
                index=0,
                message=ChatCompletionMessage(
                    content="Test response",
                    role="assistant",
                ),
            )
        ],
        usage=CompletionUsage(
            completion_tokens=5,
            prompt_tokens=10,
            total_tokens=15,
        ),
    )
    # Remove model attribute to simulate missing model
    object.__delattr__(mock_response, "model")

    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_response,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)

        # Note: NOT passing model in kwargs and response has no model
        client.chat.completions.create(
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
        )

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        # Should be None, NOT "unknown" (to avoid incorrect cost matching)
        assert props["$ai_model"] is None


def test_streaming_falls_back_to_unknown_when_no_model(mock_client):
    """Test that streaming falls back to 'unknown' when model is not available anywhere."""
    from unittest.mock import MagicMock

    # Create a chunk without model attribute
    chunk = MagicMock()
    chunk.choices = [MagicMock()]
    chunk.choices[0].delta = MagicMock()
    chunk.choices[0].delta.content = "Hello"
    chunk.choices[0].delta.role = "assistant"
    chunk.choices[0].delta.tool_calls = None
    chunk.usage = CompletionUsage(
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
    )
    # Explicitly remove model attribute
    del chunk.model

    with patch("openai.resources.chat.completions.Completions.create") as mock_create:
        mock_create.return_value = [chunk]

        client = OpenAI(api_key="test-key", posthog_client=mock_client)

        response_generator = client.chat.completions.create(
            messages=[{"role": "user", "content": "Hello"}],
            stream=True,
            posthog_distinct_id="test-id",
        )

        list(response_generator)

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        # Should fall back to "unknown"
        assert props["$ai_model"] == "unknown"


@pytest.mark.asyncio
async def test_async_streaming_chat_extracts_model_from_chunk(mock_client):
    """Test async streaming extracts model from chunk when not in kwargs."""
    chunks = [
        ChatCompletionChunk(
            id="chunk1",
            model="gpt-4o-async-stored",
            object="chat.completion.chunk",
            created=1234567890,
            choices=[
                ChoiceChunk(
                    index=0,
                    delta=ChoiceDelta(role="assistant", content="Hello"),
                    finish_reason="stop",
                )
            ],
            usage=CompletionUsage(
                prompt_tokens=10,
                completion_tokens=5,
                total_tokens=15,
            ),
        ),
    ]

    async def mock_create(self, **kwargs):
        async def chunk_iterable():
            for chunk in chunks:
                yield chunk

        return chunk_iterable()

    with patch(
        "openai.resources.chat.completions.AsyncCompletions.create", new=mock_create
    ):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)

        # Note: NOT passing model
        response_stream = await client.chat.completions.create(
            messages=[{"role": "user", "content": "Hello"}],
            stream=True,
            posthog_distinct_id="test-id",
        )

        async for _ in response_stream:
            pass

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    assert props["$ai_model"] == "gpt-4o-async-stored"


@pytest.mark.asyncio
async def test_async_streaming_responses_extracts_model_from_response(mock_client):
    """Test async Responses API streaming extracts model from chunk.response.model."""
    from unittest.mock import MagicMock

    chunks = []

    chunk1 = MagicMock()
    chunk1.type = "response.text.delta"
    chunk1.text = "Test"
    del chunk1.response
    chunks.append(chunk1)

    chunk2 = MagicMock()
    chunk2.type = "response.completed"
    chunk2.response = MagicMock()
    chunk2.response.model = "gpt-4o-mini-async-stored"
    chunk2.response.usage = make_response_usage(
        input_tokens=20,
        output_tokens=10,
        total_tokens=30,
    )
    chunk2.response.output = ["Test"]
    chunks.append(chunk2)

    async def mock_create(self, **kwargs):
        async def chunk_iterable():
            for chunk in chunks:
                yield chunk

        return chunk_iterable()

    with patch("openai.resources.responses.AsyncResponses.create", new=mock_create):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)

        response_stream = await client.responses.create(
            input=[{"role": "user", "content": "Hello"}],
            stream=True,
            posthog_distinct_id="test-id",
        )

        async for _ in response_stream:
            pass

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    assert props["$ai_model"] == "gpt-4o-mini-async-stored"


OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")


@pytest.mark.skipif(not OPENAI_API_KEY, reason="OPENAI_API_KEY is not set")
def test_integration_stop_reason(mock_client):
    client = OpenAI(api_key=OPENAI_API_KEY, posthog_client=mock_client)
    client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": "Say hi"}],
        max_tokens=5,
        posthog_distinct_id="test-id",
    )

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_stop_reason"] in ("stop", "length")
    assert props["$ai_provider"] == "openai"
    assert props["$ai_input_tokens"] > 0


@pytest.mark.asyncio
async def test_async_chat_streaming_supports_async_with(
    mock_client, streaming_tool_call_chunks
):
    """Regression test for #393: chat completions stream=True must support
    `async with` (the protocol pydantic-ai relies on)."""

    async def mock_create(self, **kwargs):
        return RecordingAsyncStream(streaming_tool_call_chunks)

    with patch(
        "openai.resources.chat.completions.AsyncCompletions.create", new=mock_create
    ):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)

        response = await client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hi"}],
            stream=True,
            posthog_distinct_id="test-id",
        )

        chunks = []
        async with response as stream:
            async for chunk in stream:
                chunks.append(chunk)

    assert chunks == streaming_tool_call_chunks
    assert mock_client.capture_ai.call_count == 1
    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]
    assert call_args["event"] == "$ai_generation"
    assert props["$ai_provider"] == "openai"
    assert props["$ai_model"] == "gpt-4"


@pytest.mark.asyncio
async def test_async_responses_streaming_supports_async_with(mock_client):
    """Regression test for #393: responses stream=True must support
    `async with`."""
    from unittest.mock import MagicMock

    chunk = MagicMock()
    chunk.type = "response.text.delta"
    chunk.text = "hello"

    async def mock_create(self, **kwargs):
        return RecordingAsyncStream([chunk])

    with patch("openai.resources.responses.AsyncResponses.create", new=mock_create):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)

        response = await client.responses.create(
            model="gpt-4o-mini",
            input=[{"role": "user", "content": "Hi"}],
            stream=True,
            posthog_distinct_id="test-id",
        )

        async with response as stream:
            received = [c async for c in stream]

    assert received == [chunk]
    assert mock_client.capture_ai.call_count == 1


@pytest.mark.asyncio
async def test_async_chat_streaming_early_exit_closes_provider_stream(
    mock_client, streaming_tool_call_chunks
):
    """Breaking out of the stream early must close the underlying provider
    stream (release the HTTP connection) and still capture the event."""
    source = RecordingAsyncStream(streaming_tool_call_chunks)

    async def mock_create(self, **kwargs):
        return source

    with patch(
        "openai.resources.chat.completions.AsyncCompletions.create", new=mock_create
    ):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)

        response = await client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hi"}],
            stream=True,
            posthog_distinct_id="test-id",
        )

        async with response as stream:
            async for _ in stream:
                break

    assert source.closed is True
    assert mock_client.capture_ai.call_count == 1


def test_chat_streaming_supports_with_and_proxies_provider_stream(
    mock_client, streaming_tool_call_chunks
):
    """Sync chat completions stream=True must keep the `openai.Stream` API:
    `with`, and attributes such as `.response`."""
    source = RecordingStream(streaming_tool_call_chunks)

    with patch(
        "openai.resources.chat.completions.Completions.create", return_value=source
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)

        response = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hi"}],
            stream=True,
            posthog_distinct_id="test-id",
        )

        assert response.response == "provider-response"
        with response as stream:
            chunks = list(stream)

    assert chunks == streaming_tool_call_chunks
    assert source.closed is True
    assert mock_client.capture_ai.call_count == 1
    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]
    assert call_args["event"] == "$ai_generation"
    assert props["$ai_provider"] == "openai"
    assert props["$ai_model"] == "gpt-4"


def test_responses_streaming_supports_with_and_proxies_provider_stream(mock_client):
    """Sync responses stream=True must keep the `openai.Stream` API."""
    from unittest.mock import MagicMock

    chunk = MagicMock()
    chunk.type = "response.text.delta"
    chunk.text = "hello"
    source = RecordingStream([chunk])

    with patch("openai.resources.responses.Responses.create", return_value=source):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)

        response = client.responses.create(
            model="gpt-4o-mini",
            input=[{"role": "user", "content": "Hi"}],
            stream=True,
            posthog_distinct_id="test-id",
        )

        assert response.response == "provider-response"
        with response as stream:
            received = list(stream)

    assert received == [chunk]
    assert source.closed is True
    assert mock_client.capture_ai.call_count == 1


def test_chat_streaming_early_exit_closes_provider_stream(
    mock_client, streaming_tool_call_chunks
):
    """Breaking out of a sync stream early must close the underlying provider
    stream (release the HTTP connection) and still capture the event."""
    source = RecordingStream(streaming_tool_call_chunks)

    with patch(
        "openai.resources.chat.completions.Completions.create", return_value=source
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)

        response = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hi"}],
            stream=True,
            posthog_distinct_id="test-id",
        )

        with response as stream:
            for _ in stream:
                break

    assert source.closed is True
    assert mock_client.capture_ai.call_count == 1


def test_chat_streaming_close_closes_provider_stream(
    mock_client, streaming_tool_call_chunks
):
    """Calling `close()` mid-stream, outside a `with` block, must close the
    provider stream and still capture the event."""
    source = RecordingStream(streaming_tool_call_chunks)

    with patch(
        "openai.resources.chat.completions.Completions.create", return_value=source
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)

        response = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hi"}],
            stream=True,
            posthog_distinct_id="test-id",
        )
        next(response)
        response.close()

    assert source.closed is True
    assert mock_client.capture_ai.call_count == 1


def test_multimodal_client_skips_media_redaction(mock_client, mock_openai_response):
    mock_client.enable_full_ai_capture = True
    image = "data:image/jpeg;base64," + "A" * 64

    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_openai_response,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        client.chat.completions.create(
            model="gpt-4",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": image}},
                    ],
                }
            ],
            posthog_distinct_id="test-id",
        )

        mock_client.capture.assert_not_called()
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        assert props["$ai_input"][0]["content"][0]["image_url"]["url"] == image


# --- posthog_provider_override -----------------------------------------------
#
# OpenAI-compatible providers (DeepSeek, Groq, Mistral, etc.) are used through
# this same wrapper via a custom `base_url`. Without an override, every event
# reports `$ai_provider: "openai"`, which breaks PostHog's cost attribution for
# those calls. `posthog_provider_override` lets a caller correct just the
# reported provider without changing how the (OpenAI-shaped) response is
# parsed.


def test_provider_override_chat_completions(mock_client, mock_openai_response):
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_openai_response,
    ) as mock_create:
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
            posthog_properties={"foo": "bar"},
            posthog_provider_override="deepseek",
        )

        assert response == mock_openai_response
        assert mock_create.call_count == 1
        # The override must never reach the underlying OpenAI request.
        assert "posthog_provider_override" not in mock_create.call_args.kwargs

        assert mock_client.capture_ai.call_count == 1
        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]

        assert props["$ai_provider"] == "deepseek"
        assert props["$ai_model"] == "gpt-4"
        # Overriding the provider must not clobber other posthog_properties.
        assert props["foo"] == "bar"


def test_provider_override_omitted_defaults_to_openai(
    mock_client, mock_openai_response
):
    """Regression guard: omitting posthog_provider_override must leave
    $ai_provider exactly as it was before the parameter existed."""
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_openai_response,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
        )

        assert mock_client.capture_ai.call_count == 1
        props = mock_client.capture_ai.call_args[1]["properties"]
        assert props["$ai_provider"] == "openai"


def test_provider_override_streaming_chat_completions(mock_client):
    chunks = [
        ChatCompletionChunk(
            id="chunk1",
            model="gpt-4",
            object="chat.completion.chunk",
            created=1234567890,
            choices=[
                ChoiceChunk(
                    index=0,
                    delta=ChoiceDelta(role="assistant", content="Hello"),
                    finish_reason="stop",
                )
            ],
            usage=CompletionUsage(
                prompt_tokens=10,
                completion_tokens=5,
                total_tokens=15,
            ),
        ),
    ]

    with patch("openai.resources.chat.completions.Completions.create") as mock_create:
        mock_create.return_value = chunks

        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response_generator = client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            stream=True,
            posthog_distinct_id="test-id",
            posthog_provider_override="groq",
        )

        list(response_generator)

        assert "posthog_provider_override" not in mock_create.call_args.kwargs
        assert mock_client.capture_ai.call_count == 1
        props = mock_client.capture_ai.call_args[1]["properties"]
        assert props["$ai_provider"] == "groq"
        assert props["$ai_model"] == "gpt-4"


def test_provider_override_responses_api(
    mock_client, mock_openai_response_with_responses_api
):
    with patch(
        "openai.resources.responses.Responses.create",
        return_value=mock_openai_response_with_responses_api,
    ) as mock_create:
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.responses.create(
            model="gpt-4o-mini",
            input="Hello",
            posthog_distinct_id="test-id",
            posthog_provider_override="xai",
        )

        assert response == mock_openai_response_with_responses_api
        assert "posthog_provider_override" not in mock_create.call_args.kwargs
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]
        assert props["$ai_provider"] == "xai"
        assert props["$ai_model"] == "gpt-4o-mini"


def test_provider_override_embeddings(mock_client, mock_embedding_response):
    with patch(
        "openai.resources.embeddings.Embeddings.create",
        return_value=mock_embedding_response,
    ) as mock_create:
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.embeddings.create(
            model="text-embedding-3-small",
            input="Hello world",
            posthog_distinct_id="test-id",
            posthog_provider_override="mistral",
        )

        assert response == mock_embedding_response
        assert "posthog_provider_override" not in mock_create.call_args.kwargs
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]
        assert props["$ai_provider"] == "mistral"
        assert props["$ai_model"] == "text-embedding-3-small"


def test_provider_override_chat_completions_parse(mock_client, mock_openai_response):
    with patch(
        "openai.resources.chat.completions.Completions.parse",
        return_value=mock_openai_response,
    ) as mock_parse:
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        response = client.chat.completions.parse(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            response_format={"type": "json_object"},
            posthog_distinct_id="test-id",
            posthog_provider_override="cerebras",
        )

        assert response == mock_openai_response
        assert mock_parse.call_count == 1
        assert "posthog_provider_override" not in mock_parse.call_args.kwargs
        assert mock_client.capture_ai.call_count == 1

        call_args = mock_client.capture_ai.call_args[1]
        props = call_args["properties"]
        assert props["$ai_provider"] == "cerebras"
        assert props["$ai_model"] == "gpt-4"


@pytest.mark.asyncio
async def test_async_provider_override_chat_completions(
    mock_client, mock_openai_response
):
    mock_create = AsyncMock(return_value=mock_openai_response)

    with patch(
        "openai.resources.chat.completions.AsyncCompletions.create", new=mock_create
    ):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)

        response = await client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
            posthog_provider_override="together",
        )

    assert response == mock_openai_response
    mock_create.assert_awaited_once()
    assert "posthog_provider_override" not in mock_create.call_args.kwargs
    assert mock_client.capture_ai.call_count == 1

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_provider"] == "together"
    assert props["$ai_model"] == "gpt-4"


@pytest.mark.asyncio
async def test_async_provider_override_omitted_defaults_to_openai(
    mock_client, mock_openai_response
):
    """Regression guard for the async path: omitting posthog_provider_override
    must leave $ai_provider exactly as it was before the parameter existed."""
    mock_create = AsyncMock(return_value=mock_openai_response)

    with patch(
        "openai.resources.chat.completions.AsyncCompletions.create", new=mock_create
    ):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)

        await client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
        )

    assert mock_client.capture_ai.call_count == 1
    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_provider"] == "openai"


@pytest.mark.asyncio
async def test_async_provider_override_streaming_chat_completions(
    mock_client, streaming_tool_call_chunks
):
    captured_kwargs = {}

    async def mock_create(self, **kwargs):
        captured_kwargs["kwargs"] = kwargs

        async def chunk_iterable():
            for chunk in streaming_tool_call_chunks:
                yield chunk

        return chunk_iterable()

    with patch(
        "openai.resources.chat.completions.AsyncCompletions.create", new=mock_create
    ):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)

        response_stream = await client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            stream=True,
            posthog_distinct_id="test-id",
            posthog_provider_override="fireworks",
        )

        chunks = []
        async for chunk in response_stream:
            chunks.append(chunk)

    assert "posthog_provider_override" not in captured_kwargs["kwargs"]
    assert len(chunks) == len(streaming_tool_call_chunks)

    assert mock_client.capture_ai.call_count == 1
    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_provider"] == "fireworks"
    assert props["$ai_model"] == "gpt-4"


@pytest.mark.asyncio
async def test_async_provider_override_embeddings(mock_client, mock_embedding_response):
    mock_create = AsyncMock(return_value=mock_embedding_response)

    with patch("openai.resources.embeddings.AsyncEmbeddings.create", new=mock_create):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)

        response = await client.embeddings.create(
            model="text-embedding-3-small",
            input="Hello world",
            posthog_distinct_id="test-id",
            posthog_provider_override="perplexity",
        )

    assert response == mock_embedding_response
    assert mock_create.await_count == 1
    assert "posthog_provider_override" not in mock_create.call_args.kwargs
    assert mock_client.capture_ai.call_count == 1

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_provider"] == "perplexity"
    assert props["$ai_model"] == "text-embedding-3-small"


def test_served_service_tier_lands_in_model_parameters(
    mock_client, mock_openai_response
):
    mock_openai_response.service_tier = "flex"
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_openai_response,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
        )

        props = mock_client.capture_ai.call_args[1]["properties"]
        assert props["$ai_model_parameters"]["service_tier"] == "flex"
        assert props["$ai_service_tier"] == "flex"


def test_response_without_service_tier_omits_it(mock_client, mock_openai_response):
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=mock_openai_response,
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        client.chat.completions.create(
            model="gpt-4",
            messages=[{"role": "user", "content": "Hello"}],
            posthog_distinct_id="test-id",
        )

        props = mock_client.capture_ai.call_args[1]["properties"]
        assert "service_tier" not in props["$ai_model_parameters"]
        assert "$ai_service_tier" not in props


def test_streaming_state_tracks_served_service_tier():
    from types import SimpleNamespace

    from posthog.ai.openai._streaming import (
        _ChatCompletionsStreamState,
        _ResponsesStreamState,
    )

    chat_state = _ChatCompletionsStreamState()
    chat_state.process_chunk(SimpleNamespace(service_tier="flex", choices=[]))
    assert chat_state.service_tier == "flex"

    responses_state = _ResponsesStreamState()
    responses_state.process_chunk(
        SimpleNamespace(response=SimpleNamespace(service_tier="flex"), type="other")
    )
    assert responses_state.service_tier == "flex"


def _responses_stream_with_tiers():
    """A Responses stream as OpenAI sends it for ``service_tier="auto"``: the
    created and in_progress events echo the requested tier, and only the
    terminal response names the tier that served the request."""
    from types import SimpleNamespace

    def event(type_, service_tier, status, usage=None, output=None):
        return SimpleNamespace(
            type=type_,
            response=SimpleNamespace(
                model="gpt-4o-mini",
                service_tier=service_tier,
                status=status,
                usage=usage,
                output=output or [],
                incomplete_details=None,
            ),
        )

    return [
        event("response.created", "auto", "in_progress"),
        event("response.in_progress", "auto", "in_progress"),
        event(
            "response.completed",
            "default",
            "completed",
            usage=make_response_usage(
                input_tokens=20, output_tokens=10, total_tokens=30
            ),
        ),
    ]


def test_streaming_responses_reports_tier_from_terminal_response(mock_client):
    with patch("openai.resources.responses.Responses.create") as mock_create:
        mock_create.return_value = iter(_responses_stream_with_tiers())

        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        list(
            client.responses.create(
                model="gpt-4o-mini",
                input="Hello",
                service_tier="auto",
                stream=True,
                posthog_distinct_id="test-id",
            )
        )

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_service_tier"] == "default"
    assert props["$ai_model_parameters"]["service_tier"] == "default"


@pytest.mark.asyncio
async def test_async_streaming_responses_reports_tier_from_terminal_response(
    mock_client,
):
    async def mock_create(self, **kwargs):
        async def events():
            for event in _responses_stream_with_tiers():
                yield event

        return events()

    with patch("openai.resources.responses.AsyncResponses.create", new=mock_create):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)
        stream = await client.responses.create(
            model="gpt-4o-mini",
            input="Hello",
            service_tier="auto",
            stream=True,
            posthog_distinct_id="test-id",
        )
        async for _ in stream:
            pass

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_service_tier"] == "default"
    assert props["$ai_model_parameters"]["service_tier"] == "default"


def _options_chat_completion():
    return ChatCompletion(
        id="test",
        model="gpt-4",
        object="chat.completion",
        created=1741476542,
        choices=[
            Choice(
                finish_reason="stop",
                index=0,
                message=ChatCompletionMessage(content="Hi", role="assistant"),
            )
        ],
        usage=CompletionUsage(completion_tokens=1, prompt_tokens=2, total_tokens=3),
    )


def _options_chat_chunks():
    return [
        ChatCompletionChunk(
            id="chunk",
            model="gpt-4",
            object="chat.completion.chunk",
            created=1741476542,
            choices=[
                ChoiceChunk(
                    index=0, delta=ChoiceDelta(content="Hi"), finish_reason="stop"
                )
            ],
            usage=CompletionUsage(completion_tokens=1, prompt_tokens=2, total_tokens=3),
        )
    ]


def _options_response():
    return Response(
        id="test",
        model="gpt-4o-mini",
        object="response",
        created_at=1741476542,
        status="completed",
        error=None,
        incomplete_details=None,
        instructions=None,
        max_output_tokens=None,
        tools=[],
        tool_choice="auto",
        output=[],
        parallel_tool_calls=True,
        previous_response_id=None,
        usage=make_response_usage(input_tokens=2, output_tokens=1, total_tokens=3),
        user=None,
        metadata={},
    )


def _options_response_chunks():
    chunk = MagicMock()
    chunk.type = "response.completed"
    chunk.response.usage = make_response_usage(
        input_tokens=2, output_tokens=1, total_tokens=3
    )
    chunk.response.output = []
    return [chunk]


def _options_embedding():
    return CreateEmbeddingResponse(
        data=[Embedding(embedding=[0.1], index=0, object="embedding")],
        model="text-embedding-3-small",
        object="list",
        usage=Usage(prompt_tokens=2, total_tokens=2),
    )


_CHAT_KWARGS = {"model": "gpt-4", "messages": [{"role": "user", "content": "Hi"}]}
_RESPONSES_KWARGS = {"model": "gpt-4o-mini", "input": "Hi"}

# id, provider module, provider class, method, wrapper accessor, call kwargs,
# response factory, whether the call streams
OPENAI_OPTIONS_CALLS = [
    (
        "chat_create",
        "openai.resources.chat.completions",
        "Completions",
        "create",
        lambda client: client.chat.completions.create,
        _CHAT_KWARGS,
        _options_chat_completion,
        False,
    ),
    (
        "chat_create_stream",
        "openai.resources.chat.completions",
        "Completions",
        "create",
        lambda client: client.chat.completions.create,
        {**_CHAT_KWARGS, "stream": True},
        _options_chat_chunks,
        True,
    ),
    (
        "chat_parse",
        "openai.resources.chat.completions",
        "Completions",
        "parse",
        lambda client: client.chat.completions.parse,
        _CHAT_KWARGS,
        _options_chat_completion,
        False,
    ),
    (
        "beta_chat_parse",
        "openai.resources.chat.completions",
        "Completions",
        "parse",
        lambda client: client.beta.chat.completions.parse,
        _CHAT_KWARGS,
        _options_chat_completion,
        False,
    ),
    (
        "responses_create",
        "openai.resources.responses",
        "Responses",
        "create",
        lambda client: client.responses.create,
        _RESPONSES_KWARGS,
        _options_response,
        False,
    ),
    (
        "responses_create_stream",
        "openai.resources.responses",
        "Responses",
        "create",
        lambda client: client.responses.create,
        {**_RESPONSES_KWARGS, "stream": True},
        _options_response_chunks,
        True,
    ),
    (
        "responses_parse",
        "openai.resources.responses",
        "Responses",
        "parse",
        lambda client: client.responses.parse,
        _RESPONSES_KWARGS,
        _options_response,
        False,
    ),
    (
        "embeddings_create",
        "openai.resources.embeddings",
        "Embeddings",
        "create",
        lambda client: client.embeddings.create,
        {"model": "text-embedding-3-small", "input": "Hi"},
        _options_embedding,
        False,
    ),
]


def _recording_provider_method(make_response, is_async, stream, provider_calls):
    def respond(kwargs):
        provider_calls.append(kwargs)
        response = make_response()
        if not stream:
            return response
        return RecordingAsyncStream(response) if is_async else RecordingStream(response)

    if is_async:

        async def async_method(self, **kwargs):
            return respond(kwargs)

        return async_method

    def method(self, **kwargs):
        return respond(kwargs)

    return method


@pytest.mark.parametrize(
    "case", POSTHOG_OPTIONS_CASES, ids=[case[0] for case in POSTHOG_OPTIONS_CASES]
)
@pytest.mark.parametrize(
    "call", OPENAI_OPTIONS_CALLS, ids=[call[0] for call in OPENAI_OPTIONS_CALLS]
)
@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
async def test_posthog_options_reach_capture_and_not_the_provider(
    mock_client, caplog, is_async, call, case
):
    _, module, class_name, method, accessor, call_kwargs, make_response, stream = call
    _, distinct_id, posthog_options, expected, warns = case
    provider_class = f"Async{class_name}" if is_async else class_name
    provider_calls = []

    with patch(
        f"{module}.{provider_class}.{method}",
        new=_recording_provider_method(make_response, is_async, stream, provider_calls),
    ):
        client_class = AsyncOpenAI if is_async else OpenAI
        client = client_class(api_key="test-key", posthog_client=mock_client)
        with caplog.at_level(logging.WARNING, logger="posthog"):
            result = accessor(client)(
                **call_kwargs, **posthog_call_kwargs(distinct_id, posthog_options)
            )
            if is_async:
                result = await result
            if stream:
                if is_async:
                    _ = [chunk async for chunk in result]
                else:
                    list(result)

    assert len(provider_calls) == 1
    assert not any(key.startswith("posthog_") for key in provider_calls[0])
    assert mock_client.capture_ai.call_count == 1
    assert_captured_options(
        mock_client.capture_ai.call_args.kwargs, expected, warns, caplog
    )


def test_posthog_options_beat_context_options_and_super_options():
    from posthog import new_context, set_context_option
    from posthog.capture_event import _to_v1_event
    from posthog.client import Client

    sent = []
    posthog_client = Client(
        "phc_test",
        send=False,
        before_send=lambda msg: sent.append(msg) or msg,
        super_options={"cookieless_mode": False, "disable_skew_correction": True},
    )

    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=_options_chat_completion(),
    ):
        client = OpenAI(api_key="test-key", posthog_client=posthog_client)
        with new_context():
            set_context_option("cookieless_mode", False)
            set_context_option("product_tour_id", "tour-1")
            client.chat.completions.create(
                **_CHAT_KWARGS,
                posthog_distinct_id="user-1",
                posthog_options={"cookieless_mode": True},
            )
            client.chat.completions.create(**_CHAT_KWARGS, posthog_distinct_id="user-1")

    assert [_to_v1_event(msg)["options"] for msg in sent] == [
        {
            "cookieless_mode": True,
            "product_tour_id": "tour-1",
            "disable_skew_correction": True,
        },
        {
            "cookieless_mode": False,
            "product_tour_id": "tour-1",
            "disable_skew_correction": True,
        },
    ]
