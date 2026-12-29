import json
import logging
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from posthog.test.ai.utils import (
    POSTHOG_OPTIONS_CASES,
    RecordingAsyncStream,
    assert_captured_options,
    posthog_call_kwargs,
)

try:
    from google import genai as google_genai

    from posthog.ai.gemini import Client

    GEMINI_AVAILABLE = True
except ImportError:
    GEMINI_AVAILABLE = False

GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")

pytestmark = pytest.mark.skipif(
    not GEMINI_AVAILABLE, reason="Google Gemini package is not available"
)


@pytest.fixture
def mock_client():
    with patch("posthog.client.Client") as mock_client:
        mock_client.privacy_mode = False
        yield mock_client


@pytest.fixture
def mock_gemini_response():
    mock_response = MagicMock()
    mock_response.text = "Test response from Gemini"

    mock_usage = MagicMock()
    mock_usage.prompt_token_count = 20
    mock_usage.candidates_token_count = 10
    # Ensure cache and reasoning tokens are not present (not MagicMock)
    mock_usage.cached_content_token_count = 0
    mock_usage.thoughts_token_count = 0
    # Make model_dump() return a proper dict for serialization
    mock_usage.model_dump.return_value = {
        "prompt_token_count": 20,
        "candidates_token_count": 10,
        "cached_content_token_count": 0,
        "thoughts_token_count": 0,
    }
    mock_response.usage_metadata = mock_usage

    mock_candidate = MagicMock()
    mock_candidate.text = "Test response from Gemini"
    mock_finish_reason = MagicMock()
    mock_finish_reason.name = "STOP"
    mock_candidate.finish_reason = mock_finish_reason
    mock_content = MagicMock()
    mock_part = MagicMock()
    mock_part.text = "Test response from Gemini"
    mock_content.parts = [mock_part]
    mock_candidate.content = mock_content
    mock_response.candidates = [mock_candidate]

    return mock_response


@pytest.fixture
def mock_google_genai_client():
    """Mock for the new google-genai Client"""
    with patch.object(google_genai, "Client") as mock_client_class:
        mock_client_instance = MagicMock()
        mock_models = MagicMock()
        mock_client_instance.models = mock_models
        mock_client_class.return_value = mock_client_instance
        yield mock_client_instance


@pytest.fixture
def mock_gemini_response_with_function_calls():
    mock_response = MagicMock()

    # Mock usage metadata
    mock_usage = MagicMock()
    mock_usage.prompt_token_count = 25
    mock_usage.candidates_token_count = 15
    mock_usage.cached_content_token_count = 0
    mock_usage.thoughts_token_count = 0
    # Make model_dump() return a proper dict for serialization
    mock_usage.model_dump.return_value = {
        "prompt_token_count": 25,
        "candidates_token_count": 15,
        "cached_content_token_count": 0,
        "thoughts_token_count": 0,
    }
    mock_response.usage_metadata = mock_usage

    # Mock function call
    mock_function_call = MagicMock()
    mock_function_call.name = "get_current_weather"
    mock_function_call.args = {"location": "San Francisco"}

    # Mock text part 1
    mock_text_part1 = MagicMock()
    mock_text_part1.text = "I'll check the weather for you."
    # Make hasattr(part, "text") return True
    type(mock_text_part1).text = mock_text_part1.text

    # Mock text part 2
    mock_text_part2 = MagicMock()
    mock_text_part2.text = " Let me look that up."
    type(mock_text_part2).text = mock_text_part2.text

    # Mock function call part - need to ensure hasattr() works correctly
    mock_function_part = MagicMock()
    mock_function_part.function_call = mock_function_call
    # Make hasattr(part, "function_call") return True
    type(mock_function_part).function_call = mock_function_part.function_call
    # Ensure hasattr(part, "text") returns False for the function part
    del mock_function_part.text

    # Mock content with 2 text parts and 1 function call part
    mock_content = MagicMock()
    mock_content.parts = [mock_text_part1, mock_text_part2, mock_function_part]

    # Mock candidate
    mock_candidate = MagicMock()
    mock_candidate.content = mock_content
    mock_response.candidates = [mock_candidate]

    return mock_response


@pytest.fixture
def mock_gemini_response_function_calls_only():
    mock_response = MagicMock()

    # Mock usage metadata
    mock_usage = MagicMock()
    mock_usage.prompt_token_count = 30
    mock_usage.candidates_token_count = 12
    mock_usage.cached_content_token_count = 0
    mock_usage.thoughts_token_count = 0
    # Make model_dump() return a proper dict for serialization
    mock_usage.model_dump.return_value = {
        "prompt_token_count": 30,
        "candidates_token_count": 12,
        "cached_content_token_count": 0,
        "thoughts_token_count": 0,
    }
    mock_response.usage_metadata = mock_usage

    # Mock function call
    mock_function_call = MagicMock()
    mock_function_call.name = "get_current_weather"
    mock_function_call.args = {"location": "New York", "unit": "fahrenheit"}

    # Mock function call part (no text part) - need to ensure hasattr() works correctly
    mock_function_part = MagicMock()
    mock_function_part.function_call = mock_function_call
    # Make hasattr(part, "function_call") return True
    type(mock_function_part).function_call = mock_function_part.function_call
    # Ensure hasattr(part, "text") returns False for the function part
    del mock_function_part.text

    # Mock content with only function call part
    mock_content = MagicMock()
    mock_content.parts = [mock_function_part]

    # Mock candidate
    mock_candidate = MagicMock()
    mock_candidate.content = mock_content
    mock_response.candidates = [mock_candidate]

    return mock_response


def test_new_client_basic_generation(
    mock_client, mock_google_genai_client, mock_gemini_response
):
    """Test the new Client/Models API structure"""
    mock_google_genai_client.models.generate_content.return_value = mock_gemini_response

    client = Client(api_key="test-key", posthog_client=mock_client)

    response = client.models.generate_content(
        model="gemini-2.0-flash",
        contents=["Tell me a fun fact about hedgehogs"],
        posthog_distinct_id="test-id",
        posthog_properties={"foo": "bar"},
    )

    assert response == mock_gemini_response
    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    assert call_args["distinct_id"] == "test-id"
    assert call_args["event"] == "$ai_generation"
    assert props["$ai_provider"] == "gemini"
    assert props["$ai_model"] == "gemini-2.0-flash"
    assert props["$ai_input_tokens"] == 20
    assert props["$ai_output_tokens"] == 10
    assert props["foo"] == "bar"
    assert "$ai_trace_id" in props
    assert props["$ai_latency"] > 0
    assert props["$ai_stop_reason"] == "STOP"
    # Verify raw usage metadata is passed for backend processing
    assert "$ai_usage" in props
    assert props["$ai_usage"] is not None
    # Verify it's JSON-serializable
    json.dumps(props["$ai_usage"])
    # Verify it has expected structure
    assert isinstance(props["$ai_usage"], dict)
    assert "prompt_token_count" in props["$ai_usage"]
    assert "candidates_token_count" in props["$ai_usage"]


def test_new_client_streaming_with_generate_content_stream(
    mock_client, mock_google_genai_client
):
    """Test the new generate_content_stream method"""

    def mock_streaming_response():
        mock_chunk1 = MagicMock()
        mock_chunk1.text = "Hello "
        mock_usage1 = MagicMock()
        mock_usage1.prompt_token_count = 10
        mock_usage1.candidates_token_count = 5
        mock_usage1.cached_content_token_count = 0
        mock_usage1.thoughts_token_count = 0
        mock_chunk1.usage_metadata = mock_usage1

        mock_chunk2 = MagicMock()
        mock_chunk2.text = "world!"
        mock_usage2 = MagicMock()
        mock_usage2.prompt_token_count = 10
        mock_usage2.candidates_token_count = 10
        mock_usage2.cached_content_token_count = 0
        mock_usage2.thoughts_token_count = 0
        mock_chunk2.usage_metadata = mock_usage2

        yield mock_chunk1
        yield mock_chunk2

    # Mock the generate_content_stream method
    mock_google_genai_client.models.generate_content_stream.return_value = (
        mock_streaming_response()
    )

    client = Client(api_key="test-key", posthog_client=mock_client)

    response = client.models.generate_content_stream(
        model="gemini-2.0-flash",
        contents=["Write a short story"],
        posthog_distinct_id="test-id",
        posthog_properties={"feature": "streaming"},
    )

    chunks = list(response)
    assert len(chunks) == 2
    assert chunks[0].text == "Hello "
    assert chunks[1].text == "world!"

    # Check that the streaming event was captured
    assert mock_client.capture_ai.call_count == 1
    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    assert call_args["distinct_id"] == "test-id"
    assert call_args["event"] == "$ai_generation"
    assert props["$ai_provider"] == "gemini"
    assert props["$ai_model"] == "gemini-2.0-flash"
    assert props["$ai_input_tokens"] == 10
    assert props["$ai_output_tokens"] == 10
    assert props["feature"] == "streaming"
    assert isinstance(props["$ai_latency"], float)


def test_new_client_streaming_with_tools(mock_client, mock_google_genai_client):
    """Test that tools are captured in streaming mode"""

    def mock_streaming_response():
        mock_chunk1 = MagicMock()
        mock_chunk1.text = "I'll check "
        mock_usage1 = MagicMock()
        mock_usage1.prompt_token_count = 15
        mock_usage1.candidates_token_count = 5
        mock_usage1.cached_content_token_count = 0
        mock_usage1.thoughts_token_count = 0
        mock_chunk1.usage_metadata = mock_usage1

        mock_chunk2 = MagicMock()
        mock_chunk2.text = "the weather"
        mock_usage2 = MagicMock()
        mock_usage2.prompt_token_count = 15
        mock_usage2.candidates_token_count = 10
        mock_usage2.cached_content_token_count = 0
        mock_usage2.thoughts_token_count = 0
        mock_chunk2.usage_metadata = mock_usage2

        yield mock_chunk1
        yield mock_chunk2

    # Mock the generate_content_stream method
    mock_google_genai_client.models.generate_content_stream.return_value = (
        mock_streaming_response()
    )

    client = Client(api_key="test-key", posthog_client=mock_client)

    # Create mock tools configuration
    mock_tool = MagicMock()
    mock_tool.function_declarations = [
        MagicMock(
            name="get_current_weather",
            description="Gets the current weather for a given location.",
            parameters=MagicMock(
                type="OBJECT",
                properties={
                    "location": MagicMock(
                        type="STRING",
                        description="The city and state, e.g. San Francisco, CA",
                    )
                },
                required=["location"],
            ),
        )
    ]

    mock_config = MagicMock()
    mock_config.tools = [mock_tool]

    response = client.models.generate_content_stream(
        model="gemini-2.0-flash",
        contents=["What's the weather in SF?"],
        config=mock_config,
        posthog_distinct_id="test-id",
        posthog_properties={"feature": "streaming_with_tools"},
    )

    chunks = list(response)
    assert len(chunks) == 2
    assert chunks[0].text == "I'll check "
    assert chunks[1].text == "the weather"

    # Check that the streaming event was captured with tools
    assert mock_client.capture_ai.call_count == 1
    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    assert call_args["distinct_id"] == "test-id"
    assert call_args["event"] == "$ai_generation"
    assert props["$ai_provider"] == "gemini"
    assert props["$ai_model"] == "gemini-2.0-flash"
    assert props["$ai_input_tokens"] == 15
    assert props["$ai_output_tokens"] == 10
    assert props["feature"] == "streaming_with_tools"
    assert isinstance(props["$ai_latency"], float)

    # Verify that tools are captured in the $ai_tools property in streaming mode
    assert props["$ai_tools"] == [mock_tool]


def test_new_client_groups(mock_client, mock_google_genai_client, mock_gemini_response):
    """Test groups functionality with new Client API"""
    mock_google_genai_client.models.generate_content.return_value = mock_gemini_response

    client = Client(api_key="test-key", posthog_client=mock_client)

    client.models.generate_content(
        model="gemini-2.0-flash",
        contents=["Hello"],
        posthog_distinct_id="test-id",
        posthog_groups={"company": "company_123"},
    )

    call_args = mock_client.capture_ai.call_args[1]
    assert call_args["groups"] == {"company": "company_123"}


def test_new_client_privacy_mode_local(
    mock_client, mock_google_genai_client, mock_gemini_response
):
    """Test local privacy mode with new Client API"""
    mock_google_genai_client.models.generate_content.return_value = mock_gemini_response

    client = Client(api_key="test-key", posthog_client=mock_client)

    client.models.generate_content(
        model="gemini-2.0-flash",
        contents=["Hello"],
        posthog_distinct_id="test-id",
        posthog_privacy_mode=True,
    )

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]
    assert props["$ai_input"] is None
    assert props["$ai_output_choices"] is None


def test_new_client_privacy_mode_global(
    mock_client, mock_google_genai_client, mock_gemini_response
):
    """Test global privacy mode with new Client API"""
    mock_client.privacy_mode = True

    mock_google_genai_client.models.generate_content.return_value = mock_gemini_response

    client = Client(api_key="test-key", posthog_client=mock_client)

    client.models.generate_content(
        model="gemini-2.0-flash",
        contents=["Hello"],
        posthog_distinct_id="test-id",
    )

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]
    assert props["$ai_input"] is None
    assert props["$ai_output_choices"] is None


def test_new_client_different_input_formats(
    mock_client, mock_google_genai_client, mock_gemini_response
):
    """Test different input formats with new Client API"""
    mock_google_genai_client.models.generate_content.return_value = mock_gemini_response

    client = Client(api_key="test-key", posthog_client=mock_client)

    # Test string input
    client.models.generate_content(
        model="gemini-2.0-flash", contents="Hello", posthog_distinct_id="test-id"
    )
    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]
    assert props["$ai_input"] == [{"role": "user", "content": "Hello"}]

    # Test Gemini-specific format with parts array (like in the screenshot)
    mock_client.reset_mock()
    client.models.generate_content(
        model="gemini-2.0-flash",
        contents=[{"role": "user", "parts": [{"text": "hey"}]}],
        posthog_distinct_id="test-id",
    )
    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]
    assert props["$ai_input"] == [
        {"role": "user", "content": [{"type": "text", "text": "hey"}]}
    ]

    # Test multiple parts in the parts array
    mock_client.reset_mock()
    client.models.generate_content(
        model="gemini-2.0-flash",
        contents=[{"role": "user", "parts": [{"text": "Hello "}, {"text": "world"}]}],
        posthog_distinct_id="test-id",
    )
    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]
    assert props["$ai_input"] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Hello "},
                {"type": "text", "text": "world"},
            ],
        }
    ]

    # Test list input with string
    mock_client.capture_ai.reset_mock()
    client.models.generate_content(
        model="gemini-2.0-flash", contents=["List item"], posthog_distinct_id="test-id"
    )
    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]
    assert props["$ai_input"] == [{"role": "user", "content": "List item"}]


def test_new_client_model_parameters(
    mock_client, mock_google_genai_client, mock_gemini_response
):
    """Test model parameters with new Client API"""
    mock_google_genai_client.models.generate_content.return_value = mock_gemini_response

    client = Client(api_key="test-key", posthog_client=mock_client)

    client.models.generate_content(
        model="gemini-2.0-flash",
        contents=["Hello"],
        posthog_distinct_id="test-id",
        temperature=0.7,
        max_tokens=100,
    )

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]
    assert props["$ai_model_parameters"]["temperature"] == 0.7
    assert props["$ai_model_parameters"]["max_tokens"] == 100


def test_new_client_default_settings(
    mock_client, mock_google_genai_client, mock_gemini_response
):
    """Test client with default PostHog settings"""
    mock_google_genai_client.models.generate_content.return_value = mock_gemini_response

    client = Client(
        api_key="test-key",
        posthog_client=mock_client,
        posthog_distinct_id="default_user",
        posthog_properties={"team": "ai"},
        posthog_privacy_mode=False,
        posthog_groups={"company": "acme_corp"},
    )

    # Call without overriding defaults
    client.models.generate_content(model="gemini-2.0-flash", contents=["Hello"])

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    assert call_args["distinct_id"] == "default_user"
    assert call_args["groups"] == {"company": "acme_corp"}
    assert props["team"] == "ai"


def test_new_client_override_defaults(
    mock_client, mock_google_genai_client, mock_gemini_response
):
    """Test overriding client defaults per call"""
    mock_google_genai_client.models.generate_content.return_value = mock_gemini_response

    client = Client(
        api_key="test-key",
        posthog_client=mock_client,
        posthog_distinct_id="default_user",
        posthog_properties={"team": "ai"},
        posthog_privacy_mode=False,
        posthog_groups={"company": "acme_corp"},
    )

    # Override defaults in call
    client.models.generate_content(
        model="gemini-2.0-flash",
        contents=["Hello"],
        posthog_distinct_id="specific_user",
        posthog_properties={"feature": "chat", "urgent": True},
        posthog_privacy_mode=True,
        posthog_groups={"organization": "special_org"},
    )

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    # Check overrides
    assert call_args["distinct_id"] == "specific_user"
    assert call_args["groups"] == {"organization": "special_org"}
    assert props["$ai_input"] is None  # privacy mode was overridden

    # Check merged properties (defaults + call-specific)
    assert props["team"] == "ai"  # from defaults
    assert props["feature"] == "chat"  # from call
    assert props["urgent"] is True  # from call


def test_vertex_ai_parameters_passed_through(
    mock_client, mock_google_genai_client, mock_gemini_response
):
    """Test that Vertex AI parameters are properly passed to genai.Client"""
    mock_google_genai_client.models.generate_content.return_value = mock_gemini_response

    # Mock credentials object
    mock_credentials = MagicMock()
    mock_debug_config = MagicMock()
    mock_http_options = MagicMock()

    # Create client with Vertex AI parameters
    Client(
        vertexai=True,
        credentials=mock_credentials,
        project="test-project",
        location="us-central1",
        debug_config=mock_debug_config,
        http_options=mock_http_options,
        posthog_client=mock_client,
    )

    # Verify genai.Client was called with correct parameters
    google_genai.Client.assert_called_once_with(
        vertexai=True,
        credentials=mock_credentials,
        project="test-project",
        location="us-central1",
        debug_config=mock_debug_config,
        http_options=mock_http_options,
    )


def test_api_key_mode(mock_client, mock_google_genai_client):
    """Test API key authentication mode"""

    # Create client with just API key (traditional mode)
    Client(
        api_key="test-api-key",
        posthog_client=mock_client,
    )

    # Verify genai.Client was called with only api_key
    google_genai.Client.assert_called_once_with(api_key="test-api-key")


def test_vertex_ai_mode_with_optional_api_key(
    mock_client, mock_google_genai_client, mock_gemini_response
):
    """Test Vertex AI mode with optional API key"""
    mock_google_genai_client.models.generate_content.return_value = mock_gemini_response

    mock_credentials = MagicMock()

    # Create client with Vertex AI + API key
    Client(
        vertexai=True,
        api_key="test-api-key",
        credentials=mock_credentials,
        project="test-project",
        posthog_client=mock_client,
    )

    # Verify genai.Client was called with both Vertex AI params and API key
    google_genai.Client.assert_called_once_with(
        vertexai=True,
        api_key="test-api-key",
        credentials=mock_credentials,
        project="test-project",
    )


def test_tool_use_response(mock_client, mock_google_genai_client, mock_gemini_response):
    """Test that tools defined in config are captured in $ai_tools property"""
    mock_google_genai_client.models.generate_content.return_value = mock_gemini_response

    client = Client(api_key="test-key", posthog_client=mock_client)

    # Create mock tools configuration
    mock_tool = MagicMock()
    mock_tool.function_declarations = [
        MagicMock(
            name="get_current_weather",
            description="Gets the current weather for a given location.",
            parameters=MagicMock(
                type="OBJECT",
                properties={
                    "location": MagicMock(
                        type="STRING",
                        description="The city and state, e.g. San Francisco, CA",
                    )
                },
                required=["location"],
            ),
        )
    ]

    mock_config = MagicMock()
    mock_config.tools = [mock_tool]
    # Explicitly specify this config doesn't have system_instruction
    del mock_config.system_instruction

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=["hey"],
        config=mock_config,
        posthog_distinct_id="test-id",
        posthog_properties={"foo": "bar"},
    )

    assert response == mock_gemini_response
    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    assert call_args["distinct_id"] == "test-id"
    assert call_args["event"] == "$ai_generation"
    assert props["$ai_provider"] == "gemini"
    assert props["$ai_model"] == "gemini-2.5-flash"
    assert props["$ai_input"] == [{"role": "user", "content": "hey"}]
    assert props["$ai_output_choices"] == [
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "Test response from Gemini"}],
        }
    ]
    assert props["$ai_input_tokens"] == 20
    assert props["$ai_output_tokens"] == 10
    assert props["$ai_http_status"] == 200
    assert props["foo"] == "bar"
    assert isinstance(props["$ai_latency"], float)
    # Verify that tools are captured in the $ai_tools property
    assert props["$ai_tools"] == [mock_tool]


def test_tools_in_dict_config_are_captured(
    mock_client, mock_google_genai_client, mock_gemini_response
):
    """google-genai accepts config as a GenerateContentConfigDict as well"""
    mock_google_genai_client.models.generate_content.return_value = mock_gemini_response

    client = Client(api_key="test-key", posthog_client=mock_client)

    weather_tool = {
        "function_declarations": [
            {
                "name": "get_current_weather",
                "description": "Gets the current weather for a given location.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {"location": {"type": "STRING"}},
                    "required": ["location"],
                },
            }
        ]
    }

    client.models.generate_content(
        model="gemini-2.5-flash",
        contents=["hey"],
        config={"tools": [weather_tool]},
        posthog_distinct_id="test-id",
    )

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_tools"] == [weather_tool]


def test_function_calls_in_output_choices(
    mock_client, mock_google_genai_client, mock_gemini_response_with_function_calls
):
    """Test that function calls are properly included in $ai_output_choices"""
    mock_google_genai_client.models.generate_content.return_value = (
        mock_gemini_response_with_function_calls
    )

    client = Client(api_key="test-key", posthog_client=mock_client)

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=["What's the weather in San Francisco?"],
        posthog_distinct_id="test-id",
    )

    assert response == mock_gemini_response_with_function_calls
    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    assert call_args["distinct_id"] == "test-id"
    assert call_args["event"] == "$ai_generation"
    assert props["$ai_provider"] == "gemini"
    assert props["$ai_model"] == "gemini-2.5-flash"
    assert props["$ai_output_choices"] == [
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "I'll check the weather for you."},
                {"type": "text", "text": " Let me look that up."},
                {
                    "type": "function",
                    "function": {
                        "name": "get_current_weather",
                        "arguments": {"location": "San Francisco"},
                    },
                },
            ],
        }
    ]

    # Check token usage
    assert props["$ai_input_tokens"] == 25
    assert props["$ai_output_tokens"] == 15
    assert props["$ai_http_status"] == 200


def test_function_calls_only_no_content(
    mock_client, mock_google_genai_client, mock_gemini_response_function_calls_only
):
    """Test function calls without text content in $ai_output_choices"""
    mock_google_genai_client.models.generate_content.return_value = (
        mock_gemini_response_function_calls_only
    )

    client = Client(api_key="test-key", posthog_client=mock_client)

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=["Get weather for New York"],
        posthog_distinct_id="test-id",
    )

    assert response == mock_gemini_response_function_calls_only
    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    assert call_args["distinct_id"] == "test-id"
    assert call_args["event"] == "$ai_generation"
    assert props["$ai_provider"] == "gemini"
    assert props["$ai_model"] == "gemini-2.5-flash"
    assert props["$ai_output_choices"] == [
        {
            "role": "assistant",
            "content": [
                {
                    "type": "function",
                    "function": {
                        "name": "get_current_weather",
                        "arguments": {"location": "New York", "unit": "fahrenheit"},
                    },
                }
            ],
        }
    ]

    # Check token usage
    assert props["$ai_input_tokens"] == 30
    assert props["$ai_output_tokens"] == 12
    assert props["$ai_http_status"] == 200


def _function_call_response(call_id):
    from google.genai import types

    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                id=call_id, name="describe_shape", args={"sides": 3}
                            )
                        )
                    ],
                ),
                finish_reason="STOP",
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=10, candidates_token_count=5, total_token_count=15
        ),
    )


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("call_id", ["call_649034", None])
def test_function_call_ids_in_output_choices(
    mock_client, mock_google_genai_client, stream, call_id
):
    """Gemini's function-call ID is kept in $ai_output_choices when present."""
    response = _function_call_response(call_id)
    client = Client(api_key="test-key", posthog_client=mock_client)

    if stream:
        mock_google_genai_client.models.generate_content_stream.return_value = iter(
            [response]
        )
        list(
            client.models.generate_content_stream(
                model="gemini-2.5-flash",
                contents="Describe a triangle",
                posthog_distinct_id="test-id",
            )
        )
    else:
        mock_google_genai_client.models.generate_content.return_value = response
        client.models.generate_content(
            model="gemini-2.5-flash",
            contents="Describe a triangle",
            posthog_distinct_id="test-id",
        )

    expected_call = {
        "type": "function",
        "function": {"name": "describe_shape", "arguments": {"sides": 3}},
    }
    if call_id is not None:
        expected_call["id"] = call_id
    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_output_choices"] == [
        {"role": "assistant", "content": [expected_call]}
    ]


def test_function_call_ids_in_input_history(
    mock_client, mock_google_genai_client, mock_gemini_response
):
    """IDs on function_call and function_response parts in the input history are
    kept, so a tool result can be matched to its call."""
    from google.genai import types

    mock_google_genai_client.models.generate_content.return_value = mock_gemini_response
    client = Client(api_key="test-key", posthog_client=mock_client)
    client.models.generate_content(
        model="gemini-2.5-flash",
        contents=[
            types.Content(role="user", parts=[types.Part(text="Describe a triangle")]),
            types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            id="call_649034", name="describe_shape", args={"sides": 3}
                        )
                    )
                ],
            ),
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id="call_649034",
                            name="describe_shape",
                            response={"shape": "triangle"},
                        )
                    )
                ],
            ),
        ],
        posthog_distinct_id="test-id",
    )

    props = mock_client.capture_ai.call_args[1]["properties"]
    call_block, result_block = [
        block
        for message in props["$ai_input"]
        for block in (
            message["content"] if isinstance(message["content"], list) else []
        )
        if block.get("type") == "function"
    ]
    assert call_block["id"] == "call_649034"
    assert call_block["function"] == {
        "name": "describe_shape",
        "arguments": {"sides": 3},
    }
    assert result_block["tool_use_id"] == "call_649034"
    assert result_block["tool_name"] == "describe_shape"


def test_cache_and_reasoning_tokens(mock_client, mock_google_genai_client):
    """Test that cache and reasoning tokens are properly extracted"""
    # Create a mock response with cache and reasoning tokens
    mock_response = MagicMock()
    mock_response.text = "Test response with cache"

    mock_usage = MagicMock()
    mock_usage.prompt_token_count = 100
    mock_usage.candidates_token_count = 50
    mock_usage.cached_content_token_count = 30  # Cache tokens
    mock_usage.thoughts_token_count = 10  # Reasoning tokens
    mock_response.usage_metadata = mock_usage

    # Mock candidates
    mock_candidate = MagicMock()
    mock_candidate.text = "Test response with cache"
    mock_response.candidates = [mock_candidate]

    mock_google_genai_client.models.generate_content.return_value = mock_response

    client = Client(api_key="test-key", posthog_client=mock_client)

    response = client.models.generate_content(
        model="gemini-2.5-pro",
        contents="Test with cache",
        posthog_distinct_id="test-id",
    )

    assert response == mock_response
    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    # Check that all token types are present
    assert props["$ai_input_tokens"] == 100
    assert props["$ai_output_tokens"] == 50
    assert props["$ai_cache_read_input_tokens"] == 30
    assert props["$ai_reasoning_tokens"] == 10
    assert props["$ai_cache_reporting_exclusive"] is False


def test_streaming_cache_and_reasoning_tokens(mock_client, mock_google_genai_client):
    """Test that cache and reasoning tokens are properly extracted in streaming"""
    # Create mock chunks with cache and reasoning tokens
    chunk1 = MagicMock()
    chunk1.text = "Hello "
    chunk1_usage = MagicMock()
    chunk1_usage.prompt_token_count = 100
    chunk1_usage.candidates_token_count = 5
    chunk1_usage.cached_content_token_count = 30  # Cache tokens
    chunk1_usage.thoughts_token_count = 0
    # Make model_dump() return a proper dict for serialization
    chunk1_usage.model_dump.return_value = {
        "prompt_token_count": 100,
        "candidates_token_count": 5,
        "cached_content_token_count": 30,
        "thoughts_token_count": 0,
    }
    chunk1.usage_metadata = chunk1_usage

    chunk2 = MagicMock()
    chunk2.text = "world!"
    chunk2_usage = MagicMock()
    chunk2_usage.prompt_token_count = 100
    chunk2_usage.candidates_token_count = 10
    chunk2_usage.cached_content_token_count = 30  # Same cache tokens
    chunk2_usage.thoughts_token_count = 5  # Reasoning tokens
    # Make model_dump() return a proper dict for serialization
    chunk2_usage.model_dump.return_value = {
        "prompt_token_count": 100,
        "candidates_token_count": 10,
        "cached_content_token_count": 30,
        "thoughts_token_count": 5,
    }
    chunk2.usage_metadata = chunk2_usage

    mock_stream = iter([chunk1, chunk2])
    mock_google_genai_client.models.generate_content_stream.return_value = mock_stream

    client = Client(api_key="test-key", posthog_client=mock_client)

    response = client.models.generate_content_stream(
        model="gemini-2.5-pro",
        contents="Test streaming with cache",
        posthog_distinct_id="test-id",
    )

    # Consume the stream
    result = list(response)
    assert len(result) == 2

    # Check PostHog capture was called
    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    # Check that all token types are present (should use final chunk's usage)
    assert props["$ai_input_tokens"] == 100
    assert props["$ai_output_tokens"] == 10
    assert props["$ai_cache_read_input_tokens"] == 30
    assert props["$ai_reasoning_tokens"] == 5
    assert props["$ai_cache_reporting_exclusive"] is False

    # Verify raw usage is captured in streaming mode (merged from chunks)
    assert "$ai_usage" in props
    assert props["$ai_usage"] is not None
    # Verify it's JSON-serializable
    json.dumps(props["$ai_usage"])
    # Verify it has expected structure
    assert isinstance(props["$ai_usage"], dict)
    assert "prompt_token_count" in props["$ai_usage"]
    assert "candidates_token_count" in props["$ai_usage"]


def test_web_search_grounding(mock_client, mock_google_genai_client):
    """Test web search detection via grounding_metadata."""

    # Create mock response with grounding metadata
    mock_response = MagicMock()

    # Mock usage metadata
    mock_usage = MagicMock()
    mock_usage.prompt_token_count = 60
    mock_usage.candidates_token_count = 40
    mock_usage.cached_content_token_count = 0
    mock_usage.thoughts_token_count = 0
    mock_response.usage_metadata = mock_usage

    # Mock grounding metadata
    mock_grounding_chunk = MagicMock()
    mock_grounding_chunk.uri = "https://example.com"

    mock_grounding_metadata = MagicMock()
    mock_grounding_metadata.grounding_chunks = [mock_grounding_chunk]

    # Mock text part
    mock_text_part = MagicMock()
    mock_text_part.text = "According to search results..."
    type(mock_text_part).text = mock_text_part.text

    # Mock content with parts
    mock_content = MagicMock()
    mock_content.parts = [mock_text_part]

    # Mock candidate with grounding metadata
    mock_candidate = MagicMock()
    mock_candidate.content = mock_content
    mock_candidate.grounding_metadata = mock_grounding_metadata
    type(mock_candidate).grounding_metadata = mock_candidate.grounding_metadata

    mock_response.candidates = [mock_candidate]
    mock_response.text = "According to search results..."

    # Mock the generate_content method
    mock_google_genai_client.models.generate_content.return_value = mock_response

    client = Client(api_key="test-key", posthog_client=mock_client)
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents="What's the latest news?",
        posthog_distinct_id="test-id",
    )

    assert response == mock_response
    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    # Verify web search count is detected (binary for grounding)
    assert props["$ai_web_search_count"] == 1
    assert props["$ai_input_tokens"] == 60
    assert props["$ai_output_tokens"] == 40


def test_streaming_with_web_search(mock_client, mock_google_genai_client):
    """Test that web search count is properly captured in streaming mode."""

    def mock_streaming_response():
        # Create chunk 1 with grounding metadata
        mock_chunk1 = MagicMock()
        mock_chunk1.text = "According to "

        mock_usage1 = MagicMock()
        mock_usage1.prompt_token_count = 30
        mock_usage1.candidates_token_count = 5
        mock_usage1.cached_content_token_count = 0
        mock_usage1.thoughts_token_count = 0
        mock_chunk1.usage_metadata = mock_usage1

        # Add grounding metadata to first chunk
        mock_grounding_chunk = MagicMock()
        mock_grounding_chunk.uri = "https://example.com"

        mock_grounding_metadata = MagicMock()
        mock_grounding_metadata.grounding_chunks = [mock_grounding_chunk]

        mock_candidate1 = MagicMock()
        mock_candidate1.grounding_metadata = mock_grounding_metadata
        type(mock_candidate1).grounding_metadata = mock_candidate1.grounding_metadata

        mock_chunk1.candidates = [mock_candidate1]

        # Create chunk 2
        mock_chunk2 = MagicMock()
        mock_chunk2.text = "search results..."

        mock_usage2 = MagicMock()
        mock_usage2.prompt_token_count = 30
        mock_usage2.candidates_token_count = 15
        mock_usage2.cached_content_token_count = 0
        mock_usage2.thoughts_token_count = 0
        mock_chunk2.usage_metadata = mock_usage2

        mock_candidate2 = MagicMock()
        mock_chunk2.candidates = [mock_candidate2]

        yield mock_chunk1
        yield mock_chunk2

    # Mock the generate_content_stream method
    mock_google_genai_client.models.generate_content_stream.return_value = (
        mock_streaming_response()
    )

    client = Client(api_key="test-key", posthog_client=mock_client)

    response = client.models.generate_content_stream(
        model="gemini-2.5-flash",
        contents="What's the latest news?",
        posthog_distinct_id="test-id",
    )

    chunks = list(response)
    assert len(chunks) == 2
    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    # Verify web search count is detected (binary for grounding)
    assert props["$ai_web_search_count"] == 1
    assert props["$ai_input_tokens"] == 30
    assert props["$ai_output_tokens"] == 15


def test_empty_grounding_metadata_no_web_search(mock_client, mock_google_genai_client):
    """Test that empty grounding_metadata (all null fields) does not count as web search."""

    # Create mock response with empty grounding metadata (all null fields)
    mock_response = MagicMock()

    # Mock usage metadata
    mock_usage = MagicMock()
    mock_usage.prompt_token_count = 10
    mock_usage.candidates_token_count = 10
    mock_usage.cached_content_token_count = 0
    mock_usage.thoughts_token_count = 0
    mock_response.usage_metadata = mock_usage

    # Mock empty grounding metadata (all fields are None)
    mock_grounding_metadata = MagicMock()
    mock_grounding_metadata.web_search_queries = None
    mock_grounding_metadata.grounding_chunks = None
    mock_grounding_metadata.grounding_supports = None
    mock_grounding_metadata.retrieval_metadata = None
    mock_grounding_metadata.retrieval_queries = None
    mock_grounding_metadata.search_entry_point = None

    # Mock text part
    mock_text_part = MagicMock()
    mock_text_part.text = "Hey there! How can I help you today?"
    type(mock_text_part).text = mock_text_part.text

    # Mock content with parts
    mock_content = MagicMock()
    mock_content.parts = [mock_text_part]

    # Mock candidate with empty grounding metadata
    mock_candidate = MagicMock()
    mock_candidate.content = mock_content
    mock_candidate.grounding_metadata = mock_grounding_metadata
    type(mock_candidate).grounding_metadata = mock_candidate.grounding_metadata

    mock_response.candidates = [mock_candidate]
    mock_response.text = "Hey there! How can I help you today?"

    # Mock the generate_content method
    mock_google_genai_client.models.generate_content.return_value = mock_response

    client = Client(api_key="test-key", posthog_client=mock_client)

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents="Hello",
        posthog_distinct_id="test-id",
    )

    assert response == mock_response
    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    # Verify web search count is 0 (not present in properties when 0)
    assert "$ai_web_search_count" not in props
    assert props["$ai_input_tokens"] == 10
    assert props["$ai_output_tokens"] == 10


def test_empty_array_grounding_metadata_no_web_search(
    mock_client, mock_google_genai_client
):
    """Test that grounding_metadata with empty arrays does not count as web search."""

    # Create mock response with grounding metadata having empty arrays
    mock_response = MagicMock()

    # Mock usage metadata
    mock_usage = MagicMock()
    mock_usage.prompt_token_count = 15
    mock_usage.candidates_token_count = 12
    mock_usage.cached_content_token_count = 0
    mock_usage.thoughts_token_count = 0
    mock_response.usage_metadata = mock_usage

    # Mock grounding metadata with empty arrays
    mock_grounding_metadata = MagicMock()
    mock_grounding_metadata.web_search_queries = []
    mock_grounding_metadata.grounding_chunks = []
    mock_grounding_metadata.grounding_supports = []

    # Mock text part
    mock_text_part = MagicMock()
    mock_text_part.text = "I can help with that."
    type(mock_text_part).text = mock_text_part.text

    # Mock content with parts
    mock_content = MagicMock()
    mock_content.parts = [mock_text_part]

    # Mock candidate with grounding metadata containing empty arrays
    mock_candidate = MagicMock()
    mock_candidate.content = mock_content
    mock_candidate.grounding_metadata = mock_grounding_metadata
    type(mock_candidate).grounding_metadata = mock_candidate.grounding_metadata

    mock_response.candidates = [mock_candidate]
    mock_response.text = "I can help with that."

    # Mock the generate_content method
    mock_google_genai_client.models.generate_content.return_value = mock_response

    client = Client(api_key="test-key", posthog_client=mock_client)

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents="What can you do?",
        posthog_distinct_id="test-id",
    )

    assert response == mock_response
    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    # Verify web search count is 0 (not present in properties when 0)
    assert "$ai_web_search_count" not in props
    assert props["$ai_input_tokens"] == 15
    assert props["$ai_output_tokens"] == 12


@pytest.mark.parametrize("candidates_value", [None, []])
def test_falsy_candidates_no_web_search(
    mock_client, mock_google_genai_client, candidates_value
):
    """Test that response with falsy candidates does not crash web search extraction."""

    mock_response = MagicMock()

    # Mock usage metadata
    mock_usage = MagicMock()
    mock_usage.prompt_token_count = 5
    mock_usage.candidates_token_count = 8
    mock_usage.cached_content_token_count = 0
    mock_usage.thoughts_token_count = 0
    mock_response.usage_metadata = mock_usage

    # candidates attribute exists but is falsy
    mock_response.candidates = candidates_value
    mock_response.text = "Hello!"

    mock_google_genai_client.models.generate_content.return_value = mock_response

    client = Client(api_key="test-key", posthog_client=mock_client)

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents="Hi",
        posthog_distinct_id="test-id",
    )

    assert response == mock_response
    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    # Should not crash and web search count should not be present
    assert "$ai_web_search_count" not in props
    assert props["$ai_input_tokens"] == 5
    assert props["$ai_output_tokens"] == 8


@pytest.fixture
def mock_embed_content_response():
    mock_response = MagicMock()
    mock_embedding1 = MagicMock()
    mock_embedding1.values = [0.1, 0.2, 0.3]
    mock_embedding1.statistics = None
    mock_response.embeddings = [mock_embedding1]
    return mock_response


@pytest.fixture
def mock_embed_content_response_with_stats():
    mock_response = MagicMock()
    mock_embedding1 = MagicMock()
    mock_embedding1.values = [0.1, 0.2, 0.3]
    mock_stats1 = MagicMock()
    mock_stats1.token_count = 5
    mock_embedding1.statistics = mock_stats1
    mock_embedding2 = MagicMock()
    mock_embedding2.values = [0.4, 0.5, 0.6]
    mock_stats2 = MagicMock()
    mock_stats2.token_count = 8
    mock_embedding2.statistics = mock_stats2
    mock_response.embeddings = [mock_embedding1, mock_embedding2]
    return mock_response


def test_embed_content_uses_context_distinct_id(
    mock_client, mock_google_genai_client, mock_embed_content_response
):
    from posthog import identify_context, new_context

    mock_google_genai_client.models.embed_content.return_value = (
        mock_embed_content_response
    )

    client = Client(api_key="test-key", posthog_client=mock_client)
    with new_context():
        identify_context("context-user")
        client.models.embed_content(model="gemini-embedding-001", contents="Hello")

    call_args = mock_client.capture_ai.call_args[1]
    assert call_args["distinct_id"] == "context-user"
    assert call_args["event"] == "$ai_embedding"
    assert "options" not in call_args


def test_embed_content_basic(
    mock_client, mock_google_genai_client, mock_embed_content_response
):
    mock_google_genai_client.models.embed_content.return_value = (
        mock_embed_content_response
    )

    client = Client(api_key="test-key", posthog_client=mock_client)
    response = client.models.embed_content(
        model="gemini-embedding-001",
        contents="Hello world",
        posthog_distinct_id="test-id",
        posthog_properties={"foo": "bar"},
    )

    assert response == mock_embed_content_response
    assert mock_client.capture_ai.call_count == 1

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    assert call_args["distinct_id"] == "test-id"
    assert call_args["event"] == "$ai_embedding"
    assert props["$ai_provider"] == "gemini"
    assert props["$ai_model"] == "gemini-embedding-001"
    assert props["$ai_input"] == "Hello world"
    assert props["$ai_http_status"] == 200
    assert isinstance(props["$ai_latency"], float)
    assert "$ai_trace_id" in props
    assert props["$ai_base_url"] == "https://generativelanguage.googleapis.com"
    assert props["foo"] == "bar"

    # Verify the underlying call received the right args
    mock_google_genai_client.models.embed_content.assert_called_once_with(
        model="gemini-embedding-001", contents="Hello world"
    )


def test_embed_content_with_token_counts(
    mock_client, mock_google_genai_client, mock_embed_content_response_with_stats
):
    mock_google_genai_client.models.embed_content.return_value = (
        mock_embed_content_response_with_stats
    )

    client = Client(api_key="test-key", posthog_client=mock_client)
    client.models.embed_content(
        model="gemini-embedding-001",
        contents=["Hello", "World"],
        posthog_distinct_id="test-id",
    )

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_input_tokens"] == 13  # 5 + 8


def test_embed_content_without_token_counts(
    mock_client, mock_google_genai_client, mock_embed_content_response
):
    mock_google_genai_client.models.embed_content.return_value = (
        mock_embed_content_response
    )

    client = Client(api_key="test-key", posthog_client=mock_client)
    client.models.embed_content(
        model="gemini-embedding-001",
        contents="Hello",
        posthog_distinct_id="test-id",
    )

    props = mock_client.capture_ai.call_args[1]["properties"]
    # No embedding carried a token count, so the property is omitted, not 0.
    assert "$ai_input_tokens" not in props


def test_streaming_without_usage_omits_token_counts(
    mock_client, mock_google_genai_client
):
    """A stream that never reported usage omits the counts instead of sending 0."""
    chunk = MagicMock()
    chunk.text = "Hello"
    chunk.usage_metadata = None

    mock_google_genai_client.models.generate_content_stream.return_value = iter([chunk])

    client = Client(api_key="test-key", posthog_client=mock_client)
    response = client.models.generate_content_stream(
        model="gemini-2.0-flash",
        contents=["Write a short story"],
        posthog_distinct_id="test-id",
    )
    list(response)

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert "$ai_input_tokens" not in props
    assert "$ai_output_tokens" not in props


def test_embed_content_privacy_mode(
    mock_client, mock_google_genai_client, mock_embed_content_response
):
    mock_google_genai_client.models.embed_content.return_value = (
        mock_embed_content_response
    )

    client = Client(api_key="test-key", posthog_client=mock_client)
    client.models.embed_content(
        model="gemini-embedding-001",
        contents="Secret text",
        posthog_distinct_id="test-id",
        posthog_privacy_mode=True,
    )

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_input"] is None


@pytest.mark.parametrize(
    "distinct_id", [None, "", "  "], ids=["missing", "empty", "blank"]
)
def test_embed_content_no_distinct_id(
    mock_client, mock_google_genai_client, mock_embed_content_response, distinct_id
):
    mock_google_genai_client.models.embed_content.return_value = (
        mock_embed_content_response
    )

    client = Client(api_key="test-key", posthog_client=mock_client)
    client.models.embed_content(
        model="gemini-embedding-001",
        contents="Hello",
        **({"posthog_distinct_id": distinct_id} if distinct_id is not None else {}),
    )

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    # Should fall back to trace_id as distinct_id
    assert call_args["distinct_id"] == props["$ai_trace_id"]
    assert call_args["options"] == {"process_person_profile": False}
    assert "$process_person_profile" not in props


def test_embed_content_default_params(
    mock_client, mock_google_genai_client, mock_embed_content_response
):
    mock_google_genai_client.models.embed_content.return_value = (
        mock_embed_content_response
    )

    client = Client(
        api_key="test-key",
        posthog_client=mock_client,
        posthog_distinct_id="default-id",
        posthog_properties={"team": "ai"},
        posthog_groups={"company": "test-co"},
    )
    client.models.embed_content(
        model="gemini-embedding-001",
        contents="Hello",
        posthog_properties={"extra": "prop"},
    )

    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]

    assert call_args["distinct_id"] == "default-id"
    assert props["team"] == "ai"
    assert props["extra"] == "prop"
    assert call_args["groups"] == {"company": "test-co"}


def test_embed_content_error_handling(mock_client, mock_google_genai_client):
    mock_google_genai_client.models.embed_content.side_effect = Exception("API error")

    client = Client(api_key="test-key", posthog_client=mock_client)

    with pytest.raises(Exception, match="API error"):
        client.models.embed_content(
            model="gemini-embedding-001",
            contents="Hello",
            posthog_distinct_id="test-id",
        )

    # Event should still be captured
    assert mock_client.capture_ai.call_count == 1
    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_is_error"] is True
    assert props["$ai_error"] == "API error"
    assert props["$ai_http_status"] == 0


def test_embed_content_kwargs_passthrough(
    mock_client, mock_google_genai_client, mock_embed_content_response
):
    mock_google_genai_client.models.embed_content.return_value = (
        mock_embed_content_response
    )

    client = Client(api_key="test-key", posthog_client=mock_client)
    client.models.embed_content(
        model="gemini-embedding-001",
        contents="Hello",
        posthog_distinct_id="test-id",
        config={"output_dimensionality": 64},
    )

    mock_google_genai_client.models.embed_content.assert_called_once_with(
        model="gemini-embedding-001",
        contents="Hello",
        config={"output_dimensionality": 64},
    )


@pytest.mark.skipif(not GOOGLE_API_KEY, reason="GOOGLE_API_KEY is not set")
def test_embed_content_integration(mock_client):
    client = Client(api_key=GOOGLE_API_KEY, posthog_client=mock_client)
    response = client.models.embed_content(
        model="gemini-embedding-001",
        contents="Hello world",
        posthog_distinct_id="test-id",
    )

    # Verify real response
    assert response.embeddings is not None
    assert len(response.embeddings) > 0
    assert isinstance(response.embeddings[0].values, list)
    assert all(isinstance(v, float) for v in response.embeddings[0].values)

    # Verify event captured
    assert mock_client.capture_ai.call_count == 1
    call_args = mock_client.capture_ai.call_args[1]
    props = call_args["properties"]
    assert call_args["event"] == "$ai_embedding"
    assert props["$ai_provider"] == "gemini"
    assert props["$ai_model"] == "gemini-embedding-001"
    assert props["$ai_input"] == "Hello world"
    assert props["$ai_latency"] > 0


@pytest.mark.skipif(not GOOGLE_API_KEY, reason="GOOGLE_API_KEY is not set")
def test_embed_content_integration_batch(mock_client):
    client = Client(api_key=GOOGLE_API_KEY, posthog_client=mock_client)
    inputs = ["Hello", "World", "Test"]
    response = client.models.embed_content(
        model="gemini-embedding-001",
        contents=inputs,
        posthog_distinct_id="test-id",
    )

    assert response.embeddings is not None
    assert len(response.embeddings) == len(inputs)


@pytest.mark.parametrize(
    "finish_reason_name,response_text",
    [
        ("STOP", "Test"),
        ("MAX_TOKENS", "Truncated"),
    ],
)
def test_stop_reason_captured(
    mock_client, mock_google_genai_client, finish_reason_name, response_text
):
    mock_response = MagicMock()
    mock_response.text = response_text

    mock_usage = MagicMock()
    mock_usage.prompt_token_count = 10
    mock_usage.candidates_token_count = 5
    mock_usage.cached_content_token_count = 0
    mock_usage.thoughts_token_count = 0
    mock_usage.model_dump.return_value = {
        "prompt_token_count": 10,
        "candidates_token_count": 5,
    }
    mock_response.usage_metadata = mock_usage

    mock_candidate = MagicMock()
    mock_candidate.finish_reason = MagicMock()
    mock_candidate.finish_reason.name = finish_reason_name
    mock_candidate.content = MagicMock()
    mock_candidate.content.parts = [MagicMock(text=response_text)]
    mock_response.candidates = [mock_candidate]

    mock_google_genai_client.models.generate_content.return_value = mock_response

    client = Client(api_key="test-key", posthog_client=mock_client)
    client.models.generate_content(
        model="gemini-2.0-flash",
        contents=["Hello"],
        posthog_distinct_id="test-id",
    )

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_stop_reason"] == finish_reason_name


def test_stop_reason_streaming(mock_client, mock_google_genai_client):
    def mock_streaming_response():
        mock_chunk1 = MagicMock()
        mock_chunk1.text = "Hello "
        mock_usage1 = MagicMock()
        mock_usage1.prompt_token_count = 10
        mock_usage1.candidates_token_count = 5
        mock_usage1.cached_content_token_count = 0
        mock_usage1.thoughts_token_count = 0
        mock_chunk1.usage_metadata = mock_usage1
        # No candidates with finish_reason on first chunk
        mock_chunk1.candidates = []

        mock_chunk2 = MagicMock()
        mock_chunk2.text = "world!"
        mock_usage2 = MagicMock()
        mock_usage2.prompt_token_count = 10
        mock_usage2.candidates_token_count = 10
        mock_usage2.cached_content_token_count = 0
        mock_usage2.thoughts_token_count = 0
        mock_chunk2.usage_metadata = mock_usage2
        # Final chunk has finish_reason
        mock_candidate = MagicMock()
        mock_candidate.finish_reason = MagicMock()
        mock_candidate.finish_reason.name = "STOP"
        mock_candidate.content = MagicMock()
        mock_candidate.content.parts = [MagicMock(text="world!")]
        mock_chunk2.candidates = [mock_candidate]

        yield mock_chunk1
        yield mock_chunk2

    mock_google_genai_client.models.generate_content_stream.return_value = (
        mock_streaming_response()
    )

    client = Client(api_key="test-key", posthog_client=mock_client)
    response = client.models.generate_content_stream(
        model="gemini-2.0-flash",
        contents=["Hello"],
        posthog_distinct_id="test-id",
    )

    list(response)

    assert mock_client.capture_ai.call_count == 1
    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_stop_reason"] == "STOP"


GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")


@pytest.mark.skipif(not GEMINI_API_KEY, reason="GEMINI_API_KEY is not set")
def test_integration_stop_reason(mock_client):
    client = Client(api_key=GEMINI_API_KEY, posthog_client=mock_client)
    client.models.generate_content(
        model="gemini-2.0-flash",
        contents="Say hi",
        posthog_distinct_id="test-id",
    )

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_stop_reason"] is not None
    assert isinstance(props["$ai_stop_reason"], str)
    assert props["$ai_provider"] == "gemini"
    assert props["$ai_input_tokens"] > 0


def _url_context_stream_chunks():
    from google.genai import types

    # URL context metadata arrives on an early chunk; usage on the last one.
    first = types.GenerateContentResponse(
        candidates=[types.Candidate(url_context_metadata=types.UrlContextMetadata())]
    )
    last = types.GenerateContentResponse(
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=20,
            tool_use_prompt_token_count=300,
            candidates_token_count=10,
            total_token_count=330,
        )
    )
    return first, last


def test_streaming_url_context_on_earlier_chunk_bills_tool_use_tokens(
    mock_client, mock_google_genai_client
):
    first, last = _url_context_stream_chunks()
    mock_google_genai_client.models.generate_content_stream.return_value = iter(
        [first, last]
    )

    client = Client(api_key="test-key", posthog_client=mock_client)
    response = client.models.generate_content_stream(
        model="gemini-2.0-flash", contents=["Summarise this page"]
    )
    list(response)

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_input_tokens"] == 320
    assert props["$ai_output_tokens"] == 10


def _gemini_stream_chunk():
    chunk = MagicMock()
    chunk.text = "Hi"
    usage = MagicMock()
    usage.prompt_token_count = 2
    usage.candidates_token_count = 1
    usage.cached_content_token_count = 0
    usage.thoughts_token_count = 0
    chunk.usage_metadata = usage
    return chunk


@pytest.fixture
def gemini_provider(mock_gemini_response, mock_embed_content_response):
    """A genai.Client mock with sync ``models`` and async ``aio.models``."""
    with patch.object(google_genai, "Client") as client_class:
        provider = MagicMock()
        provider.models.generate_content.return_value = mock_gemini_response
        provider.models.generate_content_stream.side_effect = lambda **kwargs: iter(
            [_gemini_stream_chunk()]
        )
        provider.models.embed_content.return_value = mock_embed_content_response
        provider.aio.models.generate_content = AsyncMock(
            return_value=mock_gemini_response
        )
        provider.aio.models.generate_content_stream = AsyncMock(
            side_effect=lambda **kwargs: RecordingAsyncStream([_gemini_stream_chunk()])
        )
        provider.aio.models.embed_content = AsyncMock(
            return_value=mock_embed_content_response
        )
        client_class.return_value = provider
        yield provider


# id, client class, models accessor, whether the surface is async
GEMINI_SURFACES = [
    ("client_models", "Client", lambda client: client.models, False),
    ("client_aio_models", "Client", lambda client: client.aio.models, True),
    ("async_client_models", "AsyncClient", lambda client: client.models, True),
]


def _gemini_client(class_name, **kwargs):
    from posthog.ai.gemini import AsyncClient

    client_class = AsyncClient if class_name == "AsyncClient" else Client
    return client_class(api_key="test-key", **kwargs)


async def _call_gemini(models, method, is_async, **kwargs):
    result = getattr(models, method)(model="gemini-2.5-flash", contents="Hi", **kwargs)
    if is_async:
        result = await result
    if method == "generate_content_stream":
        if is_async:
            _ = [chunk async for chunk in result]
        else:
            list(result)


@pytest.mark.parametrize(
    "case", POSTHOG_OPTIONS_CASES, ids=[case[0] for case in POSTHOG_OPTIONS_CASES]
)
@pytest.mark.parametrize(
    "method", ["generate_content", "generate_content_stream", "embed_content"]
)
@pytest.mark.parametrize(
    "surface", GEMINI_SURFACES, ids=[surface[0] for surface in GEMINI_SURFACES]
)
async def test_posthog_options_reach_capture_and_not_the_provider(
    mock_client, gemini_provider, caplog, surface, method, case
):
    _, class_name, accessor, is_async = surface
    _, distinct_id, posthog_options, expected, warns = case
    client = _gemini_client(class_name, posthog_client=mock_client)

    with caplog.at_level(logging.WARNING, logger="posthog"):
        await _call_gemini(
            accessor(client),
            method,
            is_async,
            **posthog_call_kwargs(distinct_id, posthog_options),
        )

    models = gemini_provider.aio.models if is_async else gemini_provider.models
    provider_method = getattr(models, method)
    assert provider_method.call_count == 1
    assert not any(
        key.startswith("posthog_") for key in provider_method.call_args.kwargs
    )
    assert mock_client.capture_ai.call_count == 1
    assert_captured_options(
        mock_client.capture_ai.call_args.kwargs, expected, warns, caplog
    )


@pytest.mark.parametrize(
    "method", ["generate_content", "generate_content_stream", "embed_content"]
)
@pytest.mark.parametrize(
    "surface", GEMINI_SURFACES, ids=[surface[0] for surface in GEMINI_SURFACES]
)
async def test_posthog_options_merge_over_client_defaults(
    mock_client, gemini_provider, surface, method
):
    _, class_name, accessor, is_async = surface
    client = _gemini_client(
        class_name,
        posthog_client=mock_client,
        posthog_options={"cookieless_mode": True, "disable_skew_correction": True},
    )

    await _call_gemini(accessor(client), method, is_async, posthog_distinct_id="u")
    await _call_gemini(
        accessor(client),
        method,
        is_async,
        posthog_distinct_id="u",
        posthog_options={"cookieless_mode": False},
    )

    assert [
        call.kwargs["options"] for call in mock_client.capture_ai.call_args_list
    ] == [
        {"cookieless_mode": True, "disable_skew_correction": True},
        {"cookieless_mode": False, "disable_skew_correction": True},
    ]


def test_non_dict_client_default_posthog_options_are_ignored(
    mock_client, gemini_provider, caplog
):
    with caplog.at_level(logging.WARNING, logger="posthog"):
        client = Client(
            api_key="test-key", posthog_client=mock_client, posthog_options="bad"
        )
        client.models.generate_content(
            model="gemini-2.5-flash", contents="Hi", posthog_distinct_id="user-1"
        )

    assert "posthog_options must be a dict" in caplog.text
    assert "options" not in mock_client.capture_ai.call_args.kwargs


def _candidate(index, *parts, finish_reason=None):
    from google.genai import types

    return types.Candidate(
        index=index,
        content=types.Content(role="model", parts=list(parts)) if parts else None,
        finish_reason=finish_reason,
    )


def _candidate_stream_cases():
    """Pairs of streamed chunks and the candidates a full response would hold."""
    from google.genai import types

    def text(value):
        return types.Part(text=value)

    weather = types.Part(
        function_call=types.FunctionCall(name="get_weather", args={"city": "Paris"})
    )
    full = [
        _candidate(0, text("Hello world"), finish_reason="STOP"),
        _candidate(1, text("Bonjour monde"), finish_reason="MAX_TOKENS"),
    ]

    return {
        "candidates_in_separate_chunks": (
            [
                [_candidate(0, text("Hello "))],
                [_candidate(1, text("Bonjour "))],
                [_candidate(0, text("world"), finish_reason="STOP")],
                [_candidate(1, text("monde"), finish_reason="MAX_TOKENS")],
            ],
            full,
        ),
        "candidates_sharing_chunks": (
            [
                [_candidate(0, text("Hello ")), _candidate(1, text("Bonjour "))],
                [
                    _candidate(0, text("world"), finish_reason="STOP"),
                    _candidate(1, text("monde"), finish_reason="MAX_TOKENS"),
                ],
            ],
            full,
        ),
        "candidates_without_an_index": (
            [
                [_candidate(None, text("Hello ")), _candidate(None, text("Bonjour "))],
                [
                    _candidate(None, text("world"), finish_reason="STOP"),
                    _candidate(None, text("monde"), finish_reason="MAX_TOKENS"),
                ],
            ],
            full,
        ),
        "tool_call_from_the_second_candidate_first": (
            [
                [_candidate(1, weather, finish_reason="MAX_TOKENS")],
                [_candidate(0, text("Hello "))],
                [_candidate(0, text("world"), finish_reason="STOP")],
            ],
            [full[0], _candidate(1, weather, finish_reason="MAX_TOKENS")],
        ),
        "candidate_without_content": (
            [
                [_candidate(0, text("Hello "))],
                [_candidate(0, text("world"), finish_reason="STOP")],
                [_candidate(1, finish_reason="SAFETY")],
            ],
            [full[0], _candidate(1, finish_reason="SAFETY")],
        ),
    }


@pytest.mark.parametrize(
    "case",
    [
        "candidates_in_separate_chunks",
        "candidates_sharing_chunks",
        "candidates_without_an_index",
        "tool_call_from_the_second_candidate_first",
        "candidate_without_content",
    ],
)
@pytest.mark.parametrize(
    "surface", GEMINI_SURFACES, ids=[surface[0] for surface in GEMINI_SURFACES]
)
async def test_streaming_keeps_candidates_apart(
    surface, case, mock_client, gemini_provider
):
    from google.genai import types

    _, class_name, models_of, is_async = surface
    chunks, candidates = _candidate_stream_cases()[case]
    stream = [types.GenerateContentResponse(candidates=chunk) for chunk in chunks]
    full = types.GenerateContentResponse(candidates=candidates)

    gemini_provider.models.generate_content_stream.side_effect = lambda **_: iter(
        stream
    )
    gemini_provider.models.generate_content.return_value = full
    gemini_provider.aio.models.generate_content_stream.side_effect = (
        lambda **_: RecordingAsyncStream(stream)
    )
    gemini_provider.aio.models.generate_content.return_value = full

    models = models_of(_gemini_client(class_name, posthog_client=mock_client))
    await _call_gemini(models, "generate_content_stream", is_async)
    await _call_gemini(models, "generate_content", is_async)

    streamed, complete = (
        call[1]["properties"] for call in mock_client.capture_ai.call_args_list
    )
    # A stream is recorded with the same output as the complete response.
    assert streamed["$ai_output_choices"] == complete["$ai_output_choices"]
    assert streamed["$ai_stop_reason"] == complete["$ai_stop_reason"] == "STOP"
