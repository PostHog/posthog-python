import base64

import pytest

try:
    from google.genai import types

    GEMINI_AVAILABLE = True
except ImportError:
    GEMINI_AVAILABLE = False

from posthog.ai.gemini.gemini_converter import (
    extract_gemini_usage_from_chunk,
    extract_gemini_content_from_chunk,
    extract_gemini_usage_from_response,
    format_gemini_input,
    format_gemini_input_with_system,
    format_gemini_response,
    format_gemini_streaming_output,
)
from posthog.ai.utils import finalize_ai_content

pytestmark = pytest.mark.skipif(
    not GEMINI_AVAILABLE, reason="google-genai not available"
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40


FILE_URI = "https://generativelanguage.googleapis.com/v1beta/files/abc"


def _system_instructions():
    if not GEMINI_AVAILABLE:
        return []
    text = {"type": "text", "text": "Be brief. "}
    part, more_part = types.Part(text="Be brief. "), types.Part(text="Use French.")
    joined = "Be brief. Use French."
    image = types.Part(inline_data=types.Blob(data=PNG, mime_type="image/png"))
    image_block = {
        "type": "image",
        "inline_data": {
            "data": base64.b64encode(PNG).decode(),
            "mime_type": "image/png",
        },
    }
    file = types.File(name="files/abc", uri=FILE_URI, mime_type="text/plain")
    file_block = {
        "type": "file",
        "file_data": {"file_uri": FILE_URI, "mime_type": "text/plain"},
    }
    return [
        pytest.param("Be brief.", "Be brief.", id="string"),
        pytest.param(part, "Be brief. ", id="part"),
        pytest.param([part, more_part], joined, id="part_list"),
        pytest.param(["Be brief. ", "Use French."], joined, id="string_list"),
        pytest.param(["Be brief. ", more_part], joined, id="mixed_list"),
        pytest.param(types.Content(parts=[part, more_part]), joined, id="content"),
        pytest.param([part, image], [text, image_block], id="image_part"),
        pytest.param(file, [file_block], id="file"),
        pytest.param([part, file], [text, file_block], id="file_in_list"),
        pytest.param({"text": "Be brief."}, "Be brief.", id="part_dict"),
        pytest.param(
            {"role": "user", "parts": [{"text": "Be brief."}]},
            "Be brief.",
            id="content_dict",
        ),
    ]


class TestGeminiSystemInstruction:
    @pytest.mark.parametrize("config_form", ["snake_case", "camelCase", "typed"])
    @pytest.mark.parametrize("instruction, expected", _system_instructions())
    def test_accepted_forms(self, instruction, expected, config_form):
        if config_form == "typed":
            config = types.GenerateContentConfig(system_instruction=instruction)
        elif config_form == "camelCase":
            config = {"systemInstruction": instruction}
        else:
            config = {"system_instruction": instruction}

        assert format_gemini_input_with_system("hi", config) == [
            {"role": "system", "content": expected},
            {"role": "user", "content": "hi"},
        ]

    @pytest.mark.parametrize("parts", [None, []])
    def test_instruction_without_parts_is_left_out(self, parts):
        config = types.GenerateContentConfig(
            system_instruction=types.Content(role="user", parts=parts)
        )

        assert format_gemini_input_with_system("hi", config) == [
            {"role": "user", "content": "hi"}
        ]

    @pytest.mark.parametrize(
        "instruction",
        [
            {"parts": 123},
            {"parts": "Be brief."},
            {"parts": {"text": "Be brief."}},
            {"parts": [{"inline_data": "not a blob"}]},
            {"function_call": "not a call"},
        ],
    )
    def test_malformed_instruction_is_recorded_as_given(self, instruction):
        config = {"system_instruction": instruction}

        assert format_gemini_input_with_system("hi", config) == [
            {"role": "system", "content": instruction},
            {"role": "user", "content": "hi"},
        ]

    def test_image_is_redacted(self):
        image = types.Blob(data=PNG + b"\xab" * 200, mime_type="image/png")
        config = types.GenerateContentConfig(
            system_instruction=[
                types.Part(text="Be brief."),
                types.Part(inline_data=image),
            ]
        )

        sanitized = finalize_ai_content(format_gemini_input_with_system("hi", config))

        assert sanitized[0]["content"] == [
            {"type": "text", "text": "Be brief."},
            {
                "type": "image",
                "inline_data": {
                    "data": "[base64 image redacted]",
                    "mime_type": "image/png",
                },
            },
        ]


class TestGeminiInputParts:
    def test_typed_video_file_part_preserved(self):
        contents = [
            types.Content(
                role="user",
                parts=[
                    types.Part(text="watch this"),
                    types.Part(
                        file_data=types.FileData(
                            file_uri="https://files/abc", mime_type="video/mp4"
                        )
                    ),
                ],
            )
        ]
        out = format_gemini_input(contents)
        assert out[0]["content"][0] == {"type": "text", "text": "watch this"}
        assert out[0]["content"][1] == {
            "type": "video",
            "file_data": {"mime_type": "video/mp4", "file_uri": "https://files/abc"},
        }

    def test_typed_inline_image_part_bytes_base64d(self):
        contents = [
            types.Content(
                role="user",
                parts=[
                    types.Part(inline_data=types.Blob(data=PNG, mime_type="image/png"))
                ],
            )
        ]
        out = format_gemini_input(contents)
        block = out[0]["content"][0]
        assert block["type"] == "image"
        assert block["inline_data"]["data"] == base64.b64encode(PNG).decode()

    def test_function_call_and_response_turns_preserved(self):
        contents = [
            types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="get_weather", args={"city": "SF"}
                        )
                    )
                ],
            ),
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            name="get_weather", response={"temp": "18C"}
                        )
                    )
                ],
            ),
        ]
        out = format_gemini_input(contents)
        call = out[0]["content"][0]
        assert call["type"] == "function"
        assert call["function"] == {"name": "get_weather", "arguments": {"city": "SF"}}
        result = out[1]["content"][0]
        assert result["type"] == "function"
        assert result["tool_name"] == "get_weather"
        assert result["content"] == {"temp": "18C"}
        assert "function" not in result

    def test_camel_case_dict_part_preserved(self):
        out = format_gemini_input(
            [
                {
                    "role": "user",
                    "parts": [
                        {
                            "inlineData": {
                                "mimeType": "image/png",
                                "data": base64.b64encode(PNG).decode(),
                            }
                        }
                    ],
                }
            ]
        )
        assert out[0]["content"][0]["type"] == "image"
        assert out[0]["content"][0]["inline_data"]["mime_type"] == "image/png"

    def test_model_dumped_part_with_none_text_keeps_image(self):
        out = format_gemini_input(
            [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": None,
                            "inline_data": {"mime_type": "image/png", "data": "AAAA"},
                        }
                    ],
                }
            ]
        )
        assert out[0]["content"] == [
            {"type": "image", "inline_data": {"mime_type": "image/png", "data": "AAAA"}}
        ]

    def test_bare_part_list_same_as_wrapped(self):
        bare = format_gemini_input(
            [types.Part(inline_data=types.Blob(data=PNG, mime_type="image/png")), "hi"]
        )
        assert bare[0]["content"][0]["type"] == "image"
        assert bare[1] == {"role": "user", "content": "hi"}

    def test_unknown_part_kind_preserved_with_label(self):
        out = format_gemini_input(
            [
                {
                    "role": "user",
                    "parts": [
                        {"executable_code": {"language": "PYTHON", "code": "1+1"}}
                    ],
                }
            ]
        )
        assert out[0]["content"][0]["type"] == "executable_code"

    def test_empty_string_text_kept(self):
        out = format_gemini_input([{"role": "user", "parts": [{"text": ""}]}])
        assert out[0]["content"] == [{"type": "text", "text": ""}]


class TestGeminiResponse:
    def test_image_generation_output_labeled_image(self):
        resp = types.GenerateContentResponse(
            candidates=[
                types.Candidate(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part(text="here you go:"),
                            types.Part(
                                inline_data=types.Blob(data=PNG, mime_type="image/png")
                            ),
                        ],
                    ),
                )
            ]
        )
        out = format_gemini_response(resp)
        blocks = out[0]["content"]
        assert blocks[0] == {"type": "text", "text": "here you go:"}
        assert blocks[1]["type"] == "image"
        assert blocks[1]["inline_data"]["mime_type"] == "image/png"
        assert blocks[1]["inline_data"]["data"] == base64.b64encode(PNG).decode()

    def test_streaming_keeps_inline_data_chunks(self):
        chunks = [
            types.GenerateContentResponse(
                candidates=[
                    types.Candidate(
                        content=types.Content(
                            role="model", parts=[types.Part(text="sure: ")]
                        )
                    )
                ]
            ),
            types.GenerateContentResponse(
                candidates=[
                    types.Candidate(
                        content=types.Content(
                            role="model",
                            parts=[
                                types.Part(
                                    inline_data=types.Blob(
                                        data=PNG, mime_type="image/png"
                                    )
                                )
                            ],
                        )
                    )
                ]
            ),
        ]
        acc: list = []
        for ch in chunks:
            blocks = extract_gemini_content_from_chunk(ch)
            if blocks:
                acc.extend(blocks)
        out = format_gemini_streaming_output(acc)
        types_seen = [b["type"] for b in out[0]["content"]]
        assert "text" in types_seen and "image" in types_seen

    def test_streaming_chunk_with_mixed_text_and_image_captures_both(self):
        chunk = types.GenerateContentResponse(
            candidates=[
                types.Candidate(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part(text="here: "),
                            types.Part(
                                inline_data=types.Blob(data=PNG, mime_type="image/png")
                            ),
                        ],
                    )
                )
            ]
        )
        blocks = extract_gemini_content_from_chunk(chunk)
        assert blocks == [
            {"type": "text", "text": "here: "},
            {
                "type": "image",
                "inline_data": {
                    "mime_type": "image/png",
                    "data": base64.b64encode(PNG).decode(),
                },
            },
        ]

        out = format_gemini_streaming_output(blocks)
        content = out[0]["content"]
        types_seen = [b["type"] for b in content]
        assert types_seen == ["text", "image"]
        assert content[0] == {"type": "text", "text": "here: "}
        assert content[1]["inline_data"]["data"] == base64.b64encode(PNG).decode()


class TestGeminiThoughtParts:
    def test_response_thought_part_becomes_thinking_block(self):
        resp = types.GenerateContentResponse(
            candidates=[
                types.Candidate(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part(text="Weighing the options...", thought=True),
                            types.Part(text='{"verdict": "yes"}'),
                        ],
                    ),
                )
            ]
        )
        out = format_gemini_response(resp)
        assert out[0]["content"] == [
            {"type": "thinking", "thinking": "Weighing the options..."},
            {"type": "text", "text": '{"verdict": "yes"}'},
        ]

    def test_input_thought_part_becomes_thinking_block(self):
        # Multi-turn callers append the model's prior content (thoughts included)
        # back into the conversation, so thought parts also arrive as input.
        contents = [
            types.Content(
                role="model",
                parts=[
                    types.Part(text="Considering...", thought=True),
                    types.Part(text="answer"),
                ],
            )
        ]
        out = format_gemini_input(contents)
        assert out[0]["content"] == [
            {"type": "thinking", "thinking": "Considering..."},
            {"type": "text", "text": "answer"},
        ]

    def test_streaming_chunk_thought_part_becomes_thinking_block(self):
        chunk = types.GenerateContentResponse(
            candidates=[
                types.Candidate(
                    content=types.Content(
                        role="model",
                        parts=[types.Part(text="Hmm, ", thought=True)],
                    )
                )
            ]
        )
        blocks = extract_gemini_content_from_chunk(chunk)
        assert blocks == [{"type": "thinking", "thinking": "Hmm, "}]

        out = format_gemini_streaming_output(
            blocks + [{"type": "text", "text": "done"}]
        )
        assert out[0]["content"] == [
            {"type": "thinking", "thinking": "Hmm, "},
            {"type": "text", "text": "done"},
        ]


class TestGeminiUsage:
    @staticmethod
    def _response(**candidate_kwargs):
        return types.GenerateContentResponse(
            candidates=[types.Candidate(**candidate_kwargs)],
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=20,
                tool_use_prompt_token_count=300,
                candidates_token_count=10,
                total_token_count=330,
            ),
        )

    def test_url_context_tool_use_tokens_count_as_input(self):
        # URL context content is billed as input.
        resp = self._response(url_context_metadata=types.UrlContextMetadata())
        for extract in (
            extract_gemini_usage_from_response,
            extract_gemini_usage_from_chunk,
        ):
            usage = extract(resp)
            assert usage["input_tokens"] == 320
            assert usage["output_tokens"] == 10

    def test_search_retrieval_tokens_are_not_billed_as_input(self):
        # Google Search retrieval is reported in tool_use_prompt_token_count but
        # is not charged as input.
        resp = self._response(
            grounding_metadata=types.GroundingMetadata(web_search_queries=["q"])
        )
        for extract in (
            extract_gemini_usage_from_response,
            extract_gemini_usage_from_chunk,
        ):
            assert extract(resp)["input_tokens"] == 20

    def test_input_tokens_without_tool_use(self):
        resp = types.GenerateContentResponse(
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=20,
                candidates_token_count=10,
                total_token_count=30,
            )
        )
        usage = extract_gemini_usage_from_response(resp)
        assert usage["input_tokens"] == 20


@pytest.mark.parametrize(
    "message, expected",
    [
        ({"role": "model", "content": 42}, {"role": "model", "content": "42"}),
        ({"content": None}, {"role": "user", "content": "None"}),
        ({"content": ""}, {"role": "user", "content": ""}),
        (
            {"role": "model", "content": [{"text": "answer"}]},
            {"role": "model", "content": [{"type": "text", "text": "answer"}]},
        ),
        (
            {"role": "model", "parts": [], "content": "ignored"},
            {"role": "model", "content": []},
        ),
        (
            {"text": "bare part"},
            {"role": "user", "content": [{"type": "text", "text": "bare part"}]},
        ),
        ({"role": "model", "text": "answer"}, {"role": "model", "content": "answer"}),
        ({"unknown": 1}, {"role": "user", "content": "{'unknown': 1}"}),
        (
            {"parts": "not a list"},
            {"role": "user", "content": "{'parts': 'not a list'}"},
        ),
    ],
)
def test_input_dictionary_field_precedence_and_content_coercion(message, expected):
    assert format_gemini_input(message) == [expected]


@pytest.mark.parametrize(
    "attributes, expected",
    [
        (
            {"role": 7, "parts": ("first", {"text": "second"})},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "first"},
                    {"type": "text", "text": "second"},
                ],
            },
        ),
        (
            {"role": None, "text": 0, "content": "ignored"},
            {"role": "user", "content": 0},
        ),
        (
            {"role": "model", "content": [{"text": "answer"}]},
            {"role": "model", "content": [{"type": "text", "text": "answer"}]},
        ),
        ({"role": "model", "content": 42}, {"role": "model", "content": "42"}),
        ({"role": "model", "content": ""}, {"role": "model", "content": ""}),
    ],
)
def test_input_object_field_precedence_and_role_validation(attributes, expected):
    from types import SimpleNamespace

    assert format_gemini_input(SimpleNamespace(**attributes)) == [expected]
