"""Event token counts trace back to a provider report: absent means unknown, 0 is a report of nothing."""

from typing import Any, Dict, Optional
from unittest.mock import patch

import pytest

from posthog.ai.types import StreamingEventData, TokenUsage
from posthog.ai.utils import capture_streaming_event


@pytest.fixture
def mock_client():
    with patch("posthog.client.Client") as mock_client:
        mock_client.privacy_mode = False
        yield mock_client


def _event_data(
    usage_stats: TokenUsage,
    provider: str = "gemini",
    properties: Optional[Dict[str, Any]] = None,
) -> StreamingEventData:
    return StreamingEventData(
        provider=provider,
        model="gemini-2.0-flash",
        base_url="https://generativelanguage.googleapis.com",
        kwargs={},
        formatted_input=[{"role": "user", "content": "hi"}],
        formatted_output=[{"role": "assistant", "content": "hello"}],
        usage_stats=usage_stats,
        latency=0.5,
        distinct_id="user-1",
        trace_id="trace-1",
        properties=properties,
        privacy_mode=False,
        groups=None,
        stop_reason=None,
    )


@pytest.mark.parametrize(
    ("usage_stats", "expected"),
    [
        (TokenUsage(), {}),
        (
            TokenUsage(input_tokens=0, output_tokens=0),
            {"$ai_input_tokens": 0, "$ai_output_tokens": 0},
        ),
        (TokenUsage(input_tokens=100), {"$ai_input_tokens": 100}),
    ],
)
def test_token_counts_trace_back_to_a_provider_report(
    mock_client, usage_stats, expected
):
    capture_streaming_event(mock_client, _event_data(usage_stats))

    props = mock_client.capture_ai.call_args[1]["properties"]
    for key in ("$ai_input_tokens", "$ai_output_tokens"):
        if key in expected:
            assert props[key] == expected[key]
        else:
            assert key not in props


@pytest.mark.parametrize(
    ("provider", "usage_stats", "expected"),
    [
        # A stream interrupted before any usage report has nothing to default:
        # a fabricated 0 would read as a report of nothing.
        ("openai", TokenUsage(), {}),
        ("anthropic", TokenUsage(), {}),
        # Reported usage keeps the historical zero-defaults.
        (
            "openai",
            TokenUsage(input_tokens=12, output_tokens=7),
            {"$ai_cache_read_input_tokens": 0, "$ai_reasoning_tokens": 0},
        ),
        (
            "anthropic",
            TokenUsage(input_tokens=10),
            {"$ai_cache_read_input_tokens": 0, "$ai_cache_creation_input_tokens": 0},
        ),
    ],
)
def test_aux_token_fields_trace_back_to_a_provider_report(
    mock_client, provider, usage_stats, expected
):
    capture_streaming_event(mock_client, _event_data(usage_stats, provider=provider))

    props = mock_client.capture_ai.call_args[1]["properties"]
    for key in (
        "$ai_cache_read_input_tokens",
        "$ai_cache_creation_input_tokens",
        "$ai_reasoning_tokens",
    ):
        if key in expected:
            assert props[key] == expected[key]
        else:
            assert key not in props


@pytest.mark.parametrize("provider", ["anthropic", "gemini", "openai"])
def test_caller_token_counts_win_over_streamed_usage(mock_client, provider):
    # As in a non-streamed call, counts passed through posthog_properties
    # replace the ones the stream reported.
    usage_stats = TokenUsage(
        input_tokens=100,
        output_tokens=10,
        cache_read_input_tokens=60,
        cache_creation_input_tokens=40,
        reasoning_tokens=30,
    )
    caller_counts = {
        "$ai_cache_read_input_tokens": 5,
        "$ai_cache_creation_input_tokens": 6,
        "$ai_reasoning_tokens": 7,
    }

    capture_streaming_event(
        mock_client,
        _event_data(usage_stats, provider=provider, properties=caller_counts),
    )

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert {key: props.get(key) for key in caller_counts} == caller_counts
    assert props["$ai_tokens_source"] == "passthrough"


@pytest.mark.parametrize("provider", ["anthropic", "gemini", "openai"])
def test_caller_falsy_and_partial_token_counts_win_over_streamed_usage(
    mock_client, provider
):
    usage_stats = TokenUsage(
        input_tokens=100,
        output_tokens=10,
        cache_read_input_tokens=60,
        cache_creation_input_tokens=40,
        reasoning_tokens=30,
        cache_reporting_exclusive=False,
    )
    caller_counts = {
        "$ai_cache_read_input_tokens": 0,
        "$ai_reasoning_tokens": 0,
    }

    capture_streaming_event(
        mock_client,
        _event_data(usage_stats, provider=provider, properties=caller_counts),
    )

    props = mock_client.capture_ai.call_args[1]["properties"]
    assert props["$ai_input_tokens"] == 100
    assert props["$ai_output_tokens"] == 10
    assert props["$ai_cache_read_input_tokens"] == 0
    assert props["$ai_cache_creation_input_tokens"] == 40
    assert props["$ai_reasoning_tokens"] == 0
    assert props["$ai_tokens_source"] == "passthrough"
    assert "$ai_cache_reporting_exclusive" not in props
