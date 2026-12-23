import json

import httpx
import pytest

from posthog.ai.openai import AsyncOpenAI, OpenAI


@pytest.fixture
def provider_response():
    def respond(request):
        body = json.loads(request.content)
        assert request.url.path == "/v1/responses"
        assert body["max_output_tokens"] == 64
        response = {
            "id": "resp_test",
            "object": "response",
            "created_at": 1741476542,
            "model": "gpt-4o-mini",
            "status": "completed",
            "output": [],
            "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
        }
        if body.get("stream"):
            event = {
                "type": "response.completed",
                "sequence_number": 0,
                "response": response,
            }
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=f"event: response.completed\ndata: {json.dumps(event)}\n\n",
            )
        return httpx.Response(200, json=response)

    return respond


@pytest.mark.parametrize("stream", [False, True])
def test_responses_captures_output_token_limit(mock_client, provider_response, stream):
    with OpenAI(
        api_key="test-key",
        posthog_client=mock_client,
        http_client=httpx.Client(transport=httpx.MockTransport(provider_response)),
    ) as client:
        response = client.responses.create(
            model="gpt-4o-mini", input="Hello", max_output_tokens=64, stream=stream
        )
        if stream:
            with response:
                assert list(response)[0].response.id == "resp_test"
        else:
            assert response.id == "resp_test"

    mock_client.capture_ai.assert_called_once()
    properties = mock_client.capture_ai.call_args.kwargs["properties"]
    assert properties["$ai_model_parameters"]["max_output_tokens"] == 64
    assert properties["$ai_output_tokens"] == 2


@pytest.mark.parametrize("stream", [False, True])
async def test_async_responses_captures_output_token_limit(
    mock_client, provider_response, stream
):
    async with AsyncOpenAI(
        api_key="test-key",
        posthog_client=mock_client,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider_response)),
    ) as client:
        response = await client.responses.create(
            model="gpt-4o-mini", input="Hello", max_output_tokens=64, stream=stream
        )
        if stream:
            async with response:
                assert [chunk async for chunk in response][0].response.id == "resp_test"
        else:
            assert response.id == "resp_test"

    mock_client.capture_ai.assert_called_once()
    properties = mock_client.capture_ai.call_args.kwargs["properties"]
    assert properties["$ai_model_parameters"]["max_output_tokens"] == 64
    assert properties["$ai_output_tokens"] == 2
