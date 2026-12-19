import types

import pytest

try:
    from openai.types.chat import ChatCompletionMessage

    OPENAI_AVAILABLE = True
except ImportError:
    OPENAI_AVAILABLE = False

from posthog.ai.openai._streaming import (
    _ChatCompletionsStreamState,
    _ResponsesStreamState,
)
from posthog.ai.openai.openai_converter import (
    accumulate_openai_tool_calls,
    extract_openai_stop_reason,
    extract_openai_tool_calls_from_chunk,
    format_openai_input,
)
from posthog.test.ai.utils import make_response_usage

pytestmark = pytest.mark.skipif(not OPENAI_AVAILABLE, reason="openai not available")


def _build_reasoning_response():
    from openai.types.responses import Response
    from openai.types.responses.response_output_message import ResponseOutputMessage
    from openai.types.responses.response_output_text import ResponseOutputText
    from openai.types.responses.response_reasoning_item import ResponseReasoningItem

    return Response(
        id="r",
        created_at=1.0,
        model="o4-mini",
        object="response",
        output=[
            ResponseReasoningItem(id="rs", summary=[], type="reasoning"),
            ResponseOutputMessage(
                id="m",
                role="assistant",
                status="completed",
                type="message",
                content=[
                    ResponseOutputText(annotations=[], text="42", type="output_text")
                ],
            ),
        ],
        parallel_tool_calls=False,
        tool_choice="auto",
        tools=[],
        usage=make_response_usage(
            input_tokens=1,
            output_tokens=1,
            total_tokens=2,
        ),
    )


def test_tool_calls_preserved_in_input():
    out = format_openai_input(
        [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "f", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "42"},
        ]
    )
    assert out[0]["tool_calls"][0]["id"] == "c1"
    assert out[0]["content"] is None
    assert out[1]["tool_call_id"] == "c1"


def test_message_object_does_not_crash():
    msg = ChatCompletionMessage(role="assistant", content="hello", refusal=None)
    out = format_openai_input([{"role": "user", "content": "hi"}, msg])
    assert out[1]["role"] == "assistant"
    assert out[1]["content"] == "hello"


def test_chat_response_keeps_refusal():
    """A refused chat completion has no content, only message.refusal, and used to be captured as []."""
    from openai.types.chat import ChatCompletion
    from openai.types.chat.chat_completion import Choice

    from posthog.ai.openai.openai_converter import format_openai_response

    response = ChatCompletion(
        id="chatcmpl-1",
        object="chat.completion",
        created=0,
        model="gpt-4o",
        choices=[
            Choice(
                index=0,
                finish_reason="stop",
                message=ChatCompletionMessage(
                    role="assistant", content=None, refusal="I can't help with that"
                ),
            )
        ],
    )

    assert format_openai_response(response) == [
        {
            "role": "assistant",
            "content": [{"type": "refusal", "refusal": "I can't help with that"}],
        }
    ]


def test_responses_output_keeps_all_items():
    from posthog.ai.openai.openai_converter import format_openai_response

    resp = _build_reasoning_response()
    out = format_openai_response(resp)
    types_seen = [b["type"] for b in out[0]["content"]]
    assert "reasoning" in types_seen
    assert any(b.get("text") == "42" for b in out[0]["content"])


def test_responses_output_dict_items_not_dropped():
    """Proxied/serialized Responses arrive dict-shaped; typed-only access used
    to read type as None and drop every item, capturing []."""
    import types

    from posthog.ai.openai.openai_converter import format_openai_response

    resp = types.SimpleNamespace(
        output=[
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "42"}],
            },
            {
                "type": "function_call",
                "call_id": "c1",
                "name": "get_weather",
                "arguments": "{}",
            },
        ]
    )

    out = format_openai_response(resp)
    content = out[0]["content"]
    assert {"type": "text", "text": "42"} in content
    assert {
        "type": "function",
        "id": "c1",
        "function": {"name": "get_weather", "arguments": "{}"},
    } in content


def test_responses_streaming_matches_nonstreaming():
    from posthog.ai.openai.openai_converter import (
        extract_openai_content_from_chunk,
        format_openai_response,
        format_openai_streaming_output,
    )

    class Completed:
        type = "response.completed"

        def __init__(self, response):
            self.response = response

    resp = _build_reasoning_response()
    acc = [extract_openai_content_from_chunk(Completed(resp), "responses")]
    streaming_out = format_openai_streaming_output(
        [a for a in acc if a is not None], "responses"
    )
    assert streaming_out == format_openai_response(resp)


def test_chat_streaming_audio_and_refusal_deltas():
    """
    `ChoiceDelta` has no declared `audio` field (only the non-streaming
    `ChatCompletionMessage` does), but the OpenAI SDK's pydantic models allow
    extra fields (`model_config = ConfigDict(extra="allow")`), so an `audio`
    delta from the gpt-4o-audio-preview streaming API round-trips as a plain
    dict via `model_validate` — no stub object needed.
    """
    from openai.types.chat.chat_completion_chunk import (
        ChatCompletionChunk,
        Choice,
        ChoiceDelta,
    )

    from posthog.ai.openai.openai_converter import (
        extract_openai_content_from_chunk,
        format_openai_streaming_output,
    )

    def _chunk(delta_kwargs):
        delta = ChoiceDelta.model_validate(delta_kwargs)
        return ChatCompletionChunk(
            id="c1",
            object="chat.completion.chunk",
            created=1,
            model="gpt-4o-audio-preview",
            choices=[Choice(index=0, delta=delta, finish_reason=None)],
        )

    chunks = [
        _chunk(
            {
                "role": "assistant",
                "audio": {"id": "a1", "transcript": "hel", "data": "AA=="},
            }
        ),
        _chunk({"audio": {"transcript": "lo", "data": "BB=="}}),
        _chunk({"refusal": "I can't help with that"}),
    ]

    accumulated = [
        item
        for item in (
            extract_openai_content_from_chunk(chunk, "chat") for chunk in chunks
        )
        if item is not None
    ]

    output = format_openai_streaming_output(accumulated, "chat")
    content = output[0]["content"]

    audio_block = next(b for b in content if b["type"] == "audio")
    assert audio_block["id"] == "a1"
    assert audio_block["transcript"] == "hello"
    assert audio_block["data"] == "AA==BB=="

    refusal_block = next(b for b in content if b["type"] == "refusal")
    assert refusal_block["refusal"] == "I can't help with that"


def _response(status, incomplete_reason=None, **extra):
    details = (
        types.SimpleNamespace(reason=incomplete_reason) if incomplete_reason else None
    )
    return types.SimpleNamespace(status=status, incomplete_details=details, **extra)


@pytest.mark.parametrize(
    "status,incomplete_reason,expected",
    [
        # Terminal statuses stand for themselves
        ("completed", None, "completed"),
        ("failed", None, "failed"),
        ("cancelled", None, "cancelled"),
        # An incomplete run is named by what cut it short
        ("incomplete", "max_output_tokens", "max_output_tokens"),
        ("incomplete", None, "incomplete"),
        # Lifecycle states of a background run are not stop reasons
        ("queued", None, None),
        ("in_progress", None, None),
    ],
)
def test_extract_stop_reason_maps_responses_statuses(
    status, incomplete_reason, expected
):
    assert extract_openai_stop_reason(_response(status, incomplete_reason)) == expected


@pytest.mark.parametrize(
    "status,incomplete_reason,expected",
    [
        ("completed", None, "completed"),
        ("incomplete", "max_output_tokens", "max_output_tokens"),
        ("failed", None, "failed"),
        ("in_progress", None, None),
    ],
)
def test_responses_stream_records_every_terminal_stop_reason(
    status, incomplete_reason, expected
):
    state = _ResponsesStreamState()
    state.process_chunk(
        types.SimpleNamespace(
            type=f"response.{status}",
            response=_response(
                status, incomplete_reason, model="gpt-4o", usage=None, output=[]
            ),
        )
    )

    assert state.stop_reason == expected


def _tool_call_chunk(*tool_calls):
    return types.SimpleNamespace(
        choices=[
            types.SimpleNamespace(
                delta=types.SimpleNamespace(content=None, tool_calls=list(tool_calls)),
                finish_reason=None,
            )
        ],
        usage=None,
    )


def _tool_call_delta(index=None, id=None, name=None, arguments=None):
    return types.SimpleNamespace(
        index=index,
        id=id,
        type="function" if id else None,
        function=types.SimpleNamespace(name=name, arguments=arguments),
    )


def test_stream_tool_calls_without_index_are_kept():
    # Some OpenAI-compatible providers send each call whole, with no index.
    state = _ChatCompletionsStreamState()
    state.process_chunk(
        _tool_call_chunk(_tool_call_delta(id="call_1", name="a", arguments="{}"))
    )
    state.process_chunk(
        _tool_call_chunk(_tool_call_delta(id="call_2", name="b", arguments='{"x": 1}'))
    )

    assert [(tc["id"], tc["function"]["name"]) for tc in state.tool_calls] == [
        ("call_1", "a"),
        ("call_2", "b"),
    ]
    assert state.tool_calls[1]["function"]["arguments"] == '{"x": 1}'


def test_stream_tool_calls_without_index_join_argument_fragments():
    tool_calls = {}
    accumulate_openai_tool_calls(
        tool_calls, [{"id": "call_1", "function": {"name": "a", "arguments": '{"q":'}}]
    )
    accumulate_openai_tool_calls(tool_calls, [{"function": {"arguments": ' "hi"}'}}])
    accumulate_openai_tool_calls(
        tool_calls, [{"id": "call_1", "function": {"arguments": ""}}]
    )

    assert list(tool_calls.values()) == [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "a", "arguments": '{"q": "hi"}'},
        }
    ]


def test_stream_tool_calls_with_index_are_unchanged():
    tool_calls = {}
    accumulate_openai_tool_calls(
        tool_calls,
        [
            {"index": 0, "id": "call_1", "function": {"name": "a", "arguments": "{"}},
            {"index": 1, "id": "call_2", "function": {"name": "b", "arguments": "{}"}},
        ],
    )
    accumulate_openai_tool_calls(
        tool_calls, [{"index": 0, "function": {"arguments": "}"}}]
    )

    assert tool_calls[0]["function"]["arguments"] == "{}"
    assert tool_calls[1]["function"]["name"] == "b"


def test_stream_tool_calls_without_index_or_id_start_a_call_per_name():
    tool_calls = {}
    accumulate_openai_tool_calls(
        tool_calls, [{"function": {"name": "a", "arguments": '{"x": 1}'}}]
    )
    accumulate_openai_tool_calls(
        tool_calls, [{"function": {"name": "b", "arguments": '{"y": 2}'}}]
    )

    assert [
        (tc["function"]["name"], tc["function"]["arguments"])
        for tc in tool_calls.values()
    ] == [("a", '{"x": 1}'), ("b", '{"y": 2}')]


def _accumulate_custom_deltas(custom_deltas):
    # Custom tool deltas as the SDK parses them: no index or id, no `function`,
    # and the undeclared `custom` field kept as a dict.
    tool_calls = {}
    for custom in custom_deltas:
        delta_tool_call = types.SimpleNamespace(
            index=None, id=None, type="custom", function=None, custom=custom
        )
        chunk = types.SimpleNamespace(
            choices=[
                types.SimpleNamespace(
                    delta=types.SimpleNamespace(tool_calls=[delta_tool_call])
                )
            ]
        )
        accumulate_openai_tool_calls(
            tool_calls, extract_openai_tool_calls_from_chunk(chunk)
        )
    return [
        (tc["function"]["name"], tc["function"]["arguments"])
        for tc in tool_calls.values()
    ]


def test_stream_custom_tool_calls_without_index_or_id_start_a_call_per_name():
    assert _accumulate_custom_deltas(
        [{"name": "a", "input": "x"}, {"name": "b", "input": "y"}]
    ) == [("a", "x"), ("b", "y")]


def test_stream_custom_tool_input_without_index_or_name_continues_latest_call():
    assert _accumulate_custom_deltas(
        [{"name": "a", "input": "print("}, {"input": "1)"}]
    ) == [("a", "print(1)")]


def test_indexless_call_does_not_corrupt_later_indexed_call():
    # A call without an index must not take a key that a later real index reuses.
    tool_calls = {}
    accumulate_openai_tool_calls(
        tool_calls, [{"id": "call_b", "function": {"name": "b", "arguments": "{}"}}]
    )
    accumulate_openai_tool_calls(
        tool_calls,
        [{"index": 0, "id": "call_a", "function": {"name": "a", "arguments": "{}"}}],
    )

    assert [(tc["id"], tc["function"]["arguments"]) for tc in tool_calls.values()] == [
        ("call_b", "{}"),
        ("call_a", "{}"),
    ]


def test_indexless_calls_keep_their_order_around_indexed_ones():
    tool_calls = {}
    accumulate_openai_tool_calls(
        tool_calls,
        [
            {"index": 0, "id": "call_a", "function": {"name": "a", "arguments": "{"}},
            {"id": "call_b", "function": {"name": "b", "arguments": "{}"}},
            {"index": 0, "function": {"arguments": "}"}},
            {"id": "call_c", "function": {"name": "c", "arguments": "{}"}},
        ],
    )

    assert [
        (tc["id"], tc["function"]["name"], tc["function"]["arguments"])
        for tc in tool_calls.values()
    ] == [
        ("call_a", "a", "{}"),
        ("call_b", "b", "{}"),
        ("call_c", "c", "{}"),
    ]


@pytest.mark.parametrize(
    "text, tool_calls, expected",
    [
        ("", None, []),
        ("hello", None, [{"type": "text", "text": "hello"}]),
        ("", [{}], [{"type": "function", "id": None, "function": {}}]),
        (
            "hello",
            [{"id": "call-1", "function": {"name": "f", "arguments": "{}"}}],
            [
                {"type": "text", "text": "hello"},
                {
                    "type": "function",
                    "id": "call-1",
                    "function": {"name": "f", "arguments": "{}"},
                },
            ],
        ),
    ],
)
def test_legacy_streaming_content_preserves_text_then_tools(text, tool_calls, expected):
    from copy import deepcopy

    from posthog.ai.openai.openai_converter import format_openai_streaming_content

    original = deepcopy(tool_calls)
    assert format_openai_streaming_content(text, tool_calls) == expected
    assert tool_calls == original


def test_responses_content_preserves_empty_values_and_field_precedence():
    from posthog.ai.openai.openai_converter import format_openai_response

    response = types.SimpleNamespace(
        output=[
            {
                "type": "message",
                "role": "developer",
                "content": [
                    {"type": "output_text", "text": ""},
                    {"type": "refusal", "refusal": "", "text": "ignored"},
                    types.SimpleNamespace(type="unknown", text="fallback"),
                    {"type": "input_image", "image_url": "https://image"},
                    {
                        "type": "input_image",
                        "image_url": "ignored",
                        "text": "text wins",
                    },
                    {"type": "unknown"},
                ],
            },
            {"type": "message", "content": 0},
            {"type": "message", "content": None},
        ]
    )
    assert format_openai_response(response) == [
        {
            "role": "developer",
            "content": [
                {"type": "text", "text": ""},
                {"type": "refusal", "refusal": ""},
                {"type": "text", "text": "fallback"},
                {"type": "image", "image": "https://image"},
                {"type": "text", "text": "text wins"},
                {"type": "text", "text": "0"},
            ],
        }
    ]


@pytest.mark.parametrize(
    "item, expected",
    [
        (42, {"role": "user", "content": "42"}),
        (None, {"role": "user", "content": "None"}),
        ("prompt", {"role": "user", "content": "prompt"}),
        (
            {"type": "function_call_output", "output": "ok"},
            {"type": "function_call_output", "output": "ok"},
        ),
        ({"type": "message", "role": "system"}, {"role": "system", "content": ""}),
        ({"type": "message", "content": None}, {"role": "user", "content": None}),
        (
            types.SimpleNamespace(role="assistant", content="typed"),
            {"role": "user", "content": "namespace(role='assistant', content='typed')"},
        ),
    ],
)
def test_responses_input_distinguishes_messages_from_typed_items(item, expected):
    assert format_openai_input(input_data=[item]) == [expected]


def test_usage_chat_fields_override_responses_even_when_null_or_zero():
    from posthog.ai.openai.openai_converter import (
        extract_openai_usage_from_chunk,
        extract_openai_usage_from_response,
    )

    usage = types.SimpleNamespace(
        input_tokens=100,
        output_tokens=50,
        input_tokens_details=types.SimpleNamespace(cached_tokens=9),
        output_tokens_details=types.SimpleNamespace(reasoning_tokens=7),
        prompt_tokens=None,
        completion_tokens=0,
        prompt_tokens_details=types.SimpleNamespace(cached_tokens=None),
        completion_tokens_details=types.SimpleNamespace(reasoning_tokens=0),
    )
    response = types.SimpleNamespace(usage=usage)
    non_streamed = extract_openai_usage_from_response(response)
    assert set(non_streamed) == {"output_tokens", "raw_usage"}
    assert non_streamed["output_tokens"] == 0
    assert non_streamed["raw_usage"]["prompt_tokens"] is None

    streamed = extract_openai_usage_from_chunk(response, "chat")
    assert set(streamed) == {
        "input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "raw_usage",
    }
    assert streamed["input_tokens"] is None
    assert streamed["output_tokens"] == streamed["reasoning_tokens"] == 0
    assert streamed["raw_usage"] == non_streamed["raw_usage"]
