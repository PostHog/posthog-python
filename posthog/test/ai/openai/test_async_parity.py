"""
End-to-end regression test for the openai async streaming property gap.

Drives the real wrapped clients through a mocked OpenAI stream, sync and async, and asserts
the async twin emits the same $ai_generation properties the sync twin does. Reuses posthog's
own fixtures so the stream shape is theirs, not mine.

FAILS on main. Would pass if the async twin called posthog.ai.utils.capture_streaming_event
the way the sync twin, anthropic and gemini all do.

  cp test_async_parity.py repo-posthog/posthog/test/ai/openai/test_async_parity.py
  .venv-posthog/bin/python -m pytest repo-posthog/posthog/test/ai/openai/test_async_parity.py -v
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from openai.types.chat import ChatCompletionChunk

from posthog.ai.openai import AsyncOpenAI, OpenAI
from posthog.test.ai.utils import make_response_usage

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get weather",
            "parameters": {},
        },
    }
]
MESSAGES = [{"role": "user", "content": "What's the weather in San Francisco?"}]


def _sync_props(mock_client, chunks):
    with patch("openai.resources.chat.completions.Completions.create") as create:
        create.return_value = chunks
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        list(
            client.chat.completions.create(
                model="gpt-4",
                messages=MESSAGES,
                tools=TOOLS,
                stream=True,
                posthog_distinct_id="test-id",
            )
        )
    return mock_client.capture_ai.call_args[1]["properties"]


async def _async_props(mock_client, chunks):
    async def create(self, **kwargs):
        async def it():
            for chunk in chunks:
                yield chunk

        return it()

    with patch("openai.resources.chat.completions.AsyncCompletions.create", new=create):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)
        stream = await client.chat.completions.create(
            model="gpt-4",
            messages=MESSAGES,
            tools=TOOLS,
            stream=True,
            posthog_distinct_id="test-id",
        )
        async for _ in stream:
            pass
    return mock_client.capture_ai.call_args[1]["properties"]


@pytest.mark.asyncio
async def test_async_streaming_emits_the_same_properties_as_sync(
    mock_client, streaming_tool_call_chunks
):
    sync_props = _sync_props(mock_client, streaming_tool_call_chunks)
    mock_client.capture_ai.reset_mock()
    async_props = await _async_props(mock_client, streaming_tool_call_chunks)

    # Guard: if the sync side stopped emitting these, the comparison below is vacuous.
    assert "$ai_usage" in sync_props
    assert sync_props["$ai_tokens_source"] == "sdk"
    assert async_props["$ai_tokens_source"] == sync_props["$ai_tokens_source"]
    assert async_props["$ai_cache_read_input_tokens"] == 0
    assert async_props["$ai_reasoning_tokens"] == 0

    missing = sorted(set(sync_props) - set(async_props))
    assert missing == [], (
        f"the async openai streaming path drops {missing} that the sync path sends"
    )


@pytest.mark.asyncio
async def test_responses_streaming_properties_have_sync_async_parity(mock_client):
    response = SimpleNamespace(
        model="gpt-4o-response",
        status="completed",
        usage=make_response_usage(11, 7, 18, cached_tokens=3),
        output=[
            SimpleNamespace(
                type="message",
                role="assistant",
                content=[SimpleNamespace(type="output_text", text="hello")],
            )
        ],
    )
    chunk = SimpleNamespace(type="response.completed", response=response)
    request = {
        "input": [{"role": "user", "content": "Hi"}],
        "stream": True,
        "posthog_distinct_id": "test-id",
        "posthog_trace_id": "shared-trace",
        "posthog_provider_override": "groq",
    }

    with patch(
        "openai.resources.responses.Responses.create", return_value=iter([chunk])
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        list(client.responses.create(**request))
    sync_props = mock_client.capture_ai.call_args.kwargs["properties"]

    async def create(self, **kwargs):
        async def chunks():
            yield chunk

        return chunks()

    mock_client.capture_ai.reset_mock()
    with patch("openai.resources.responses.AsyncResponses.create", new=create):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)
        stream = await client.responses.create(**request)
        async for _ in stream:
            pass
    async_props = mock_client.capture_ai.call_args.kwargs["properties"]

    sync_without_latency = {k: v for k, v in sync_props.items() if k != "$ai_latency"}
    async_without_latency = {k: v for k, v in async_props.items() if k != "$ai_latency"}
    assert async_without_latency == sync_without_latency
    assert async_props["$ai_model"] == "gpt-4o-response"
    assert async_props["$ai_stop_reason"] == "completed"
    assert async_props["$ai_provider"] == "groq"


@pytest.mark.asyncio
async def test_embedding_telemetry_has_sync_async_parity(mock_client):
    response = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=12, total_tokens=12))
    request = {
        "model": "text-embedding-3-small",
        "input": "private input",
        "posthog_trace_id": "shared-trace",
        "posthog_properties": {"custom": "value"},
        "posthog_privacy_mode": True,
        "posthog_groups": {"company": "test-company"},
        "posthog_provider_override": "azure",
    }
    provider_request = {
        "model": "text-embedding-3-small",
        "input": "private input",
    }

    with patch(
        "openai.resources.embeddings.Embeddings.create", return_value=response
    ) as sync_create:
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        assert client.embeddings.create(**request) is response
    sync_create.assert_called_once_with(**provider_request)
    sync_capture = mock_client.capture_ai.call_args

    async_create = AsyncMock(return_value=response)
    mock_client.capture_ai.reset_mock()
    with patch("openai.resources.embeddings.AsyncEmbeddings.create", new=async_create):
        client = AsyncOpenAI(api_key="test-key", posthog_client=mock_client)
        assert await client.embeddings.create(**request) is response
    async_create.assert_awaited_once_with(**provider_request)
    async_capture = mock_client.capture_ai.call_args

    sync_props = sync_capture.kwargs["properties"]
    async_props = async_capture.kwargs["properties"]
    sync_without_latency = {k: v for k, v in sync_props.items() if k != "$ai_latency"}
    async_without_latency = {k: v for k, v in async_props.items() if k != "$ai_latency"}

    assert async_without_latency == sync_without_latency
    assert async_props["$ai_input"] is None
    assert async_props["$ai_input_tokens"] == 12
    assert async_props["$ai_provider"] == "azure"
    assert async_capture.kwargs["options"] == sync_capture.kwargs["options"]
    assert async_capture.kwargs["options"] == {"process_person_profile": False}
    assert async_capture.kwargs["distinct_id"] == "shared-trace"
    assert async_capture.kwargs["groups"] == {"company": "test-company"}


def _chat_chunk(content, usage):
    return ChatCompletionChunk.model_validate(
        {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "sonar",
            "choices": [{"index": 0, "delta": {"content": content}}],
            "usage": usage,
        }
    )


def _chat_usage(completion_tokens, reasoning_tokens):
    return {
        "prompt_tokens": 100,
        "completion_tokens": completion_tokens,
        "total_tokens": 100 + completion_tokens,
        "prompt_tokens_details": {"cached_tokens": 40},
        "completion_tokens_details": {"reasoning_tokens": reasoning_tokens},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize(
    "usages",
    [
        pytest.param([None, None, _chat_usage(9, 3)], id="on_last_chunk"),
        # Perplexity and other OpenAI-compatible providers send the running total
        # on every chunk
        pytest.param(
            [_chat_usage(2, 1), _chat_usage(5, 2), _chat_usage(9, 3)],
            id="running_total_on_every_chunk",
        ),
        pytest.param(
            [_chat_usage(2, 1), _chat_usage(9, 3), None], id="missing_on_last_chunk"
        ),
    ],
)
async def test_chat_streaming_reports_the_latest_usage_total(
    mock_client, usages, is_async
):
    chunks = [_chat_chunk("word ", usage) for usage in usages]
    # Set on the first chunk only, so later usage must not discard the search
    chunks[0].citations = ["https://example.com"]

    if is_async:
        props = await _async_props(mock_client, chunks)
    else:
        props = _sync_props(mock_client, chunks)

    assert props["$ai_input_tokens"] == 100
    assert props["$ai_output_tokens"] == 9
    assert props["$ai_cache_read_input_tokens"] == 40
    assert props["$ai_reasoning_tokens"] == 3
    assert props["$ai_web_search_count"] == 1
    assert props["$ai_usage"]["total_tokens"] == 109


def test_sync_stream_close_after_early_exit_captures_partial_state(
    mock_client, streaming_tool_call_chunks
):
    with patch(
        "openai.resources.chat.completions.Completions.create",
        return_value=iter(streaming_tool_call_chunks),
    ):
        client = OpenAI(api_key="test-key", posthog_client=mock_client)
        stream = client.chat.completions.create(
            model="gpt-4",
            messages=MESSAGES,
            stream=True,
            posthog_distinct_id="test-id",
        )
        assert next(stream) == streaming_tool_call_chunks[0]
        stream.close()

    assert mock_client.capture_ai.call_count == 1
    assert mock_client.capture_ai.call_args.kwargs["properties"]["$ai_model"] == "gpt-4"
