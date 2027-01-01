"""
Gemini-specific conversion utilities.

This module handles the conversion of Gemini API responses and inputs
into standardized formats for PostHog tracking.
"""

from typing import Any, Dict, List, Optional, TypedDict, Union, cast

from posthog.ai.media import bytes_to_base64, normalize_part_keys, to_plain
from posthog.ai.types import (
    FormattedContentItem,
    FormattedMessage,
    TokenUsage,
)
from posthog.ai.utils import _redact_mcp_tool_credentials, serialize_raw_usage

_MEDIA_KINDS = {"image": "image", "video": "video", "audio": "audio"}
_BARE_PART_KEYS = {
    "text",
    "inline_data",
    "file_data",
    "function_call",
    "function_response",
}


def _kind_from_mime(mime: Optional[str]) -> str:
    if isinstance(mime, str):
        prefix = mime.split("/", 1)[0]
        if prefix in _MEDIA_KINDS:
            return _MEDIA_KINDS[prefix]
    return "file"


def _format_media_payload(payload: Any) -> Dict[str, Any]:
    payload = to_plain(payload)
    if isinstance(payload, dict) and isinstance(payload.get("data"), bytes):
        payload = {**payload, "data": bytes_to_base64(payload["data"])}
    return payload


def _function_call_block(name: Any, arguments: Any, call_id: Any) -> Dict[str, Any]:
    block: Dict[str, Any] = {
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }
    # Only a real string ID: Gemini omits it for some calls, and mocked parts
    # answer any attribute.
    if isinstance(call_id, str):
        block["id"] = call_id
    return block


def _format_part(part: Any) -> Optional[FormattedContentItem]:
    if isinstance(part, str):
        return {"type": "text", "text": part}
    plain = to_plain(part)
    if not isinstance(plain, dict):
        return {"type": "unknown", "part": str(plain)}
    plain = normalize_part_keys(plain)
    if plain.get("thought") is True and isinstance(plain.get("text"), str):
        # Thought summaries (thinking_config.include_thoughts) become thinking
        # blocks, matching the Anthropic shape the PostHog UI renders as reasoning.
        return {"type": "thinking", "thinking": plain["text"]}
    if "text" in plain:
        return {"type": "text", "text": plain["text"]}
    if "inline_data" in plain:
        media = _format_media_payload(plain["inline_data"])
        return {"type": _kind_from_mime(media.get("mime_type")), "inline_data": media}
    if "file_data" in plain:
        media = _format_media_payload(plain["file_data"])
        return {"type": _kind_from_mime(media.get("mime_type")), "file_data": media}
    # An uploaded File can be passed as a part. google-genai sends it as file_data.
    uri, mime_type = plain.get("uri"), plain.get("mime_type")
    if isinstance(uri, str) and isinstance(mime_type, str):
        return {
            "type": _kind_from_mime(mime_type),
            "file_data": {"file_uri": uri, "mime_type": mime_type},
        }
    return _format_gemini_tool_part(plain)


class GeminiPart(TypedDict, total=False):
    """Represents a part in a Gemini message."""

    text: str


class GeminiMessage(TypedDict, total=False):
    """Represents a Gemini message with various possible fields."""

    role: str
    parts: List[Union[GeminiPart, Dict[str, Any]]]
    content: Union[str, List[Any]]
    text: str


def _format_parts_as_content_blocks(parts: List[Any]) -> List[FormattedContentItem]:
    """
    Format Gemini parts array into structured content blocks.

    Preserves structure for multimodal content (text + images) instead of
    concatenating everything into a string.

    Args:
        parts: List of parts that may contain text, inline_data, etc.

    Returns:
        List of formatted content blocks
    """
    blocks: List[FormattedContentItem] = []
    for part in parts:
        block = _format_part(part)
        if block is not None:
            blocks.append(block)
    return blocks


def _format_dict_message(item: Dict[str, Any]) -> FormattedMessage:
    """
    Format a dictionary message into standardized format.

    Args:
        item: Dictionary containing message data

    Returns:
        Formatted message with role and content
    """

    # Handle dict format with parts array (Gemini-specific format)
    if "parts" in item and isinstance(item["parts"], list):
        content_blocks = _format_parts_as_content_blocks(item["parts"])
        return {"role": item.get("role", "user"), "content": content_blocks}

    # Handle dict with content field
    if "content" in item:
        # Lists become content blocks; other non-string content is stringified.
        return {
            "role": item.get("role", "user"),
            "content": _format_message_content(item["content"]),
        }

    if "role" not in item:
        plain = to_plain(item)
        if _is_bare_part(plain):
            return {"role": "user", "content": _format_parts_as_content_blocks([item])}

    # Handle dict with text field
    if "text" in item:
        return {"role": item.get("role", "user"), "content": item["text"]}

    # Fallback to string representation
    return {"role": "user", "content": str(item)}


def _format_object_message(item: Any) -> FormattedMessage:
    """
    Format an object (with attributes) into standardized format.

    Args:
        item: Object that may have text or parts attributes

    Returns:
        Formatted message with role and content
    """

    # Handle object with parts attribute
    if hasattr(item, "parts") and hasattr(item.parts, "__iter__"):
        content_blocks = _format_parts_as_content_blocks(list(item.parts))
        role = _object_message_role(item)

        return {"role": role, "content": content_blocks}

    # Handle a bare typed Part object (no parts/content/role attributes) — must
    # be caught before the "text" branch below, which would otherwise treat an
    # unset `.text` as empty content and drop any other part kind it carries
    plain = to_plain(item)
    if _is_bare_part(plain):
        return {"role": "user", "content": _format_parts_as_content_blocks([item])}

    # Handle object with text attribute
    if hasattr(item, "text"):
        role = _object_message_role(item)

        return {"role": role, "content": item.text}

    # Handle object with content attribute
    if hasattr(item, "content"):
        role = _object_message_role(item)

        return {"role": role, "content": _format_message_content(item.content)}

    # Fallback to string representation
    return {"role": "user", "content": str(item)}


def format_gemini_response(response: Any) -> List[FormattedMessage]:
    """
    Format a Gemini response into standardized message format.

    Args:
        response: The response object from Gemini API

    Returns:
        List of formatted messages with role and content
    """

    output: List[FormattedMessage] = []

    if response is None:
        return output

    if hasattr(response, "candidates") and response.candidates:
        for candidate in response.candidates:
            message = _format_response_candidate(candidate)
            if message is not None:
                output.append(message)

    elif hasattr(response, "text") and response.text:
        output.append(
            {
                "role": "assistant",
                "content": [{"type": "text", "text": response.text}],
            }
        )

    return output


def extract_gemini_stop_reason(response: Any) -> Optional[str]:
    """Extract stop reason from Gemini response."""
    if response and hasattr(response, "candidates") and response.candidates:
        candidate = response.candidates[0]
        finish_reason = getattr(candidate, "finish_reason", None)
        if finish_reason is not None:
            # Gemini uses enum values — convert to string name
            if hasattr(finish_reason, "name"):
                return finish_reason.name
            return str(finish_reason)
    return None


def extract_gemini_stop_reason_from_chunk(chunk: Any) -> Optional[str]:
    """Extract stop reason from a Gemini streaming chunk."""
    return extract_gemini_stop_reason(chunk)


def extract_gemini_system_instruction(config: Any) -> Optional[str]:
    """
    Extract system instruction from Gemini config parameter.

    Args:
        config: Config object or dict that may contain system instruction

    Returns:
        System instruction string if present, None otherwise
    """
    if config is None:
        return None

    # Handle different config formats
    if hasattr(config, "system_instruction"):
        return config.system_instruction
    elif isinstance(config, dict) and "system_instruction" in config:
        return config["system_instruction"]
    elif isinstance(config, dict) and "systemInstruction" in config:
        return config["systemInstruction"]

    return None


def extract_gemini_tools(kwargs: Dict[str, Any]) -> Optional[Any]:
    """
    Extract tool definitions from Gemini API kwargs.

    Args:
        kwargs: Keyword arguments passed to Gemini API

    Returns:
        Tool definitions if present, None otherwise
    """

    config: Any = kwargs.get("config")
    if hasattr(config, "tools"):
        return _redact_mcp_tool_credentials(config.tools)
    # google-genai also accepts config as a GenerateContentConfigDict
    if isinstance(config, dict) and "tools" in config:
        return _redact_mcp_tool_credentials(config["tools"])

    return None


def format_gemini_input_with_system(
    contents: Any, config: Any = None
) -> List[FormattedMessage]:
    """
    Format Gemini input contents into standardized message format, including system instruction handling.

    Args:
        contents: Input contents in various possible formats
        config: Config object or dict that may contain system instruction

    Returns:
        List of formatted messages with role and content fields, with system message prepended if needed
    """
    formatted_messages = format_gemini_input(contents)

    # Check if system instruction is provided in config parameter
    system_instruction = _format_system_instruction(
        extract_gemini_system_instruction(config)
    )

    if system_instruction is not None:
        has_system = any(msg.get("role") == "system" for msg in formatted_messages)
        if not has_system:
            from posthog.ai.types import FormattedMessage

            system_message: FormattedMessage = {
                "role": "system",
                "content": system_instruction,
            }
            formatted_messages = [system_message] + list(formatted_messages)

    return formatted_messages


def format_gemini_input(contents: Any) -> List[FormattedMessage]:
    """
    Format Gemini input contents into standardized message format for PostHog tracking.

    This function handles various input formats:
    - String inputs
    - List of strings, dicts, or objects
    - Single dict or object
    - Gemini-specific format with parts array

    Args:
        contents: Input contents in various possible formats

    Returns:
        List of formatted messages with role and content fields
    """

    # Handle string input
    if isinstance(contents, str):
        return [{"role": "user", "content": contents}]

    # Handle list input
    if isinstance(contents, list):
        formatted: List[FormattedMessage] = []

        for item in contents:
            if isinstance(item, str):
                formatted.append({"role": "user", "content": item})

            elif isinstance(item, dict):
                formatted.append(_format_dict_message(item))

            else:
                formatted.append(_format_object_message(item))

        return formatted

    # Handle single dict input
    if isinstance(contents, dict):
        return [_format_dict_message(contents)]

    # Handle single object input
    return [_format_object_message(contents)]


def extract_gemini_web_search_count(response: Any) -> int:
    """
    Extract web search count from Gemini response.

    Gemini bills per request that uses grounding, not per query.
    Returns 1 if grounding_metadata is present with actual search data, 0 otherwise.

    Args:
        response: The response from Gemini API

    Returns:
        1 if web search/grounding was used, 0 otherwise
    """

    # Check for grounding_metadata in candidates
    if hasattr(response, "candidates") and response.candidates:
        for candidate in response.candidates:
            if _has_grounding_metadata(candidate):
                return 1
            if _has_search_function(candidate):
                return 1

    return 0


def has_gemini_url_context(response: Any) -> bool:
    """Whether a response or chunk carries URL context retrieval metadata."""
    candidates = getattr(response, "candidates", None)
    if not isinstance(candidates, (list, tuple)):
        return False
    return any(getattr(c, "url_context_metadata", None) for c in candidates)


def _extract_usage_from_metadata(
    metadata: Any, bill_tool_use_tokens: bool = False
) -> TokenUsage:
    """
    Common logic to extract usage from Gemini metadata.
    Used by both streaming and non-streaming paths.

    Args:
        metadata: usage_metadata from Gemini response or chunk
        bill_tool_use_tokens: whether tool_use_prompt_token_count is billed as
            input (URL context). Google Search retrieval is not billed as input.

    Returns:
        TokenUsage with standardized usage
    """
    input_tokens = getattr(metadata, "prompt_token_count", 0)

    # Built-in tools report the retrieved content separately from
    # prompt_token_count. URL context content is billed as input; Google Search
    # retrieval is not, so only add it when the response used URL context.
    # (A response that used both tools cannot be split from these counts.)
    if bill_tool_use_tokens:
        tool_use_tokens = getattr(metadata, "tool_use_prompt_token_count", 0)
        if isinstance(tool_use_tokens, int) and tool_use_tokens > 0:
            input_tokens += tool_use_tokens

    usage = TokenUsage(
        input_tokens=input_tokens,
        output_tokens=getattr(metadata, "candidates_token_count", 0),
    )

    _add_gemini_detail_usage(usage, metadata)

    # Capture raw usage metadata for backend processing
    # Serialize to dict here in the converter (not in utils)
    serialized = serialize_raw_usage(metadata)
    if serialized:
        usage["raw_usage"] = serialized

    return usage


def extract_gemini_usage_from_response(response: Any) -> TokenUsage:
    """
    Extract usage statistics from a full Gemini response (non-streaming).

    Args:
        response: The complete response from Gemini API

    Returns:
        TokenUsage with standardized usage statistics
    """
    if not hasattr(response, "usage_metadata") or not response.usage_metadata:
        return TokenUsage()

    usage = _extract_usage_from_metadata(
        response.usage_metadata, bill_tool_use_tokens=has_gemini_url_context(response)
    )

    # Add web search count if present
    web_search_count = extract_gemini_web_search_count(response)
    if web_search_count > 0:
        usage["web_search_count"] = web_search_count

    return usage


def extract_gemini_usage_from_chunk(
    chunk: Any, url_context_seen: bool = False
) -> TokenUsage:
    """
    Extract usage statistics from a Gemini streaming chunk.

    Args:
        chunk: Streaming chunk from Gemini API
        url_context_seen: whether an earlier chunk of the same stream carried
            URL context metadata. Tool indicators can arrive on a different
            chunk than the final usage_metadata, so callers carry this flag.

    Returns:
        TokenUsage with standardized usage statistics
    """

    usage: TokenUsage = TokenUsage()

    # Extract web search count from the chunk before checking for usage_metadata
    # Web search indicators can appear on any chunk, not just those with usage data
    web_search_count = extract_gemini_web_search_count(chunk)
    if web_search_count > 0:
        usage["web_search_count"] = web_search_count

    if not hasattr(chunk, "usage_metadata") or not chunk.usage_metadata:
        return usage

    usage_from_metadata = _extract_usage_from_metadata(
        chunk.usage_metadata,
        bill_tool_use_tokens=url_context_seen or has_gemini_url_context(chunk),
    )

    # Merge the usage from metadata with any web search count we found
    usage.update(usage_from_metadata)

    return usage


def extract_gemini_content_from_chunk(
    chunk: Any,
) -> Optional[List[FormattedContentItem]]:
    """
    Extract all content blocks (text, media, function calls) from a Gemini
    streaming chunk's parts, in order.

    Args:
        chunk: Streaming chunk from Gemini API

    Returns:
        List of content block dictionaries if the chunk yields any blocks,
        None otherwise
    """

    blocks: List[FormattedContentItem] = []

    if hasattr(chunk, "candidates") and chunk.candidates:
        for candidate in chunk.candidates:
            blocks.extend(_format_candidate_parts(candidate, streaming=True))

    if not blocks and hasattr(chunk, "text") and chunk.text:
        blocks.append({"type": "text", "text": chunk.text})

    return blocks or None


def format_gemini_streaming_output(
    accumulated_content: Union[str, List[Any]],
) -> List[FormattedMessage]:
    """
    Format the final output from Gemini streaming.

    Args:
        accumulated_content: Accumulated content from streaming (string, list of strings, or list of content blocks)

    Returns:
        List of formatted messages
    """

    # Handle legacy string input (backward compatibility)
    if isinstance(accumulated_content, str):
        return [
            {
                "role": "assistant",
                "content": [{"type": "text", "text": accumulated_content}],
            }
        ]

    if isinstance(accumulated_content, list):
        content = _merge_streaming_blocks(accumulated_content)
        if content:
            return [{"role": "assistant", "content": content}]

    # Fallback for empty or unexpected input
    return [{"role": "assistant", "content": [{"type": "text", "text": ""}]}]


def extract_gemini_embedding_token_count(response) -> Optional[int]:
    """
    Extract total token count from a Gemini embed_content response.
    Token counts are only available per-embedding via Vertex AI's statistics.token_count.
    Returns None when no embedding carried a token count.
    """
    total = 0
    reported = False
    if hasattr(response, "embeddings") and response.embeddings:
        for embedding in response.embeddings:
            if hasattr(embedding, "statistics") and embedding.statistics:
                token_count = getattr(embedding.statistics, "token_count", None)
                if token_count is not None:
                    total += int(token_count)
                    reported = True
    return total if reported else None


def _format_gemini_tool_part(plain: Dict[str, Any]) -> Optional[FormattedContentItem]:
    # Gemini-native function_call/function_response parts are normalized to the
    # provider-agnostic tool-call/tool-result blocks. Emitting the raw Gemini
    # shape leaves them unrenderable and invisible to evals.
    if "function_call" in plain:
        call = to_plain(plain["function_call"]) or {}
        block: Dict[str, Any] = {
            "type": "function",
            "function": {
                "name": call.get("name"),
                "arguments": call.get("args"),
            },
        }
        if isinstance(call.get("id"), str):
            block["id"] = call["id"]
        return block
    if "function_response" in plain:
        response = to_plain(plain["function_response"]) or {}
        response_block: Dict[str, Any] = {
            "type": "function",
            "tool_name": response.get("name") or "",
            "content": response.get("response"),
        }
        if isinstance(response.get("id"), str):
            response_block["tool_use_id"] = response["id"]
        return response_block
    if not plain:
        return None
    key = next(iter(plain))
    fallback: Dict[str, Any] = {"type": key, key: to_plain(plain[key])}
    return cast(FormattedContentItem, fallback)


def _format_message_content(content: Any) -> Any:
    if isinstance(content, list):
        return _format_parts_as_content_blocks(content)
    if not isinstance(content, str):
        return str(content)
    return content


def _format_system_instruction(instruction: Any) -> Any:
    # This runs while a failed call is being reported, so an instruction that the
    # provider rejects must not raise here and hide the provider's error.
    try:
        parts = _system_instruction_parts(instruction)
        if parts is None:
            return instruction
        blocks = _format_parts_as_content_blocks(parts)
    except Exception:
        return instruction

    if not blocks:
        return None
    # Text on its own is recorded as one string, as @posthog/ai does. Blocks are
    # only needed to keep other kinds of part.
    if all(block.get("type") == "text" for block in blocks):
        return "".join(str(block.get("text")) for block in blocks)
    return blocks


def _system_instruction_parts(instruction: Any) -> Optional[List[Any]]:
    # Besides a string, google-genai accepts a Content, a Part, a File or a list of
    # parts, typed or as dicts. None means the instruction is not one of those.
    if isinstance(instruction, (list, tuple)):
        return list(instruction)
    plain = to_plain(instruction)
    if not isinstance(plain, dict):
        return None
    if "parts" in plain or "role" in plain:
        parts = plain.get("parts")
        if parts is None:
            return []
        return list(parts) if isinstance(parts, (list, tuple)) else None
    return [plain]


def _is_bare_part(plain: Any) -> bool:
    return isinstance(plain, dict) and bool(
        _BARE_PART_KEYS.intersection(normalize_part_keys(plain))
    )


def _object_message_role(item: Any) -> str:
    role = getattr(item, "role", "user") if hasattr(item, "role") else "user"
    # Ensure role is a string
    return role if isinstance(role, str) else "user"


def _format_response_part(part: Any) -> Optional[FormattedContentItem]:
    # Checked ahead of _format_part so loosely-specced MagicMock
    # fixtures (which report a truthy .text but aren't real Part
    # objects) still resolve to a text block — must stay ahead of
    # the _format_part delegation below.
    text = getattr(part, "text", None)
    if isinstance(text, str) and text:
        # `is True` so loosely-specced mocks (whose .thought is a
        # truthy Mock) still land on the text branch below.
        if getattr(part, "thought", None) is True:
            return {"type": "thinking", "thinking": text}
        else:
            return {"type": "text", "text": text}

    return _format_streaming_part(part)


def _format_response_candidate(candidate: Any) -> Optional[FormattedMessage]:
    if hasattr(candidate, "content") and candidate.content:
        content = _format_candidate_parts(candidate, streaming=False)

        if content:
            return {
                "role": "assistant",
                "content": content,
            }

    elif hasattr(candidate, "text") and candidate.text:
        return {
            "role": "assistant",
            "content": [{"type": "text", "text": candidate.text}],
        }

    return None


def _has_grounding_metadata(candidate: Any) -> bool:
    if hasattr(candidate, "grounding_metadata") and candidate.grounding_metadata:
        grounding_metadata = candidate.grounding_metadata

        # Check if web_search_queries exists and is non-empty
        if hasattr(grounding_metadata, "web_search_queries"):
            queries = grounding_metadata.web_search_queries

            if queries is not None and len(queries) > 0:
                return True

        # Check if grounding_chunks exists and is non-empty
        if hasattr(grounding_metadata, "grounding_chunks"):
            chunks = grounding_metadata.grounding_chunks

            if chunks is not None and len(chunks) > 0:
                return True

    return False


def _has_search_function(candidate: Any) -> bool:
    # Also check for google_search or grounding in function call names
    if hasattr(candidate, "content") and candidate.content:
        if hasattr(candidate.content, "parts") and candidate.content.parts:
            for part in candidate.content.parts:
                if _is_search_function_part(part):
                    return True
    return False


def _add_gemini_detail_usage(usage: TokenUsage, metadata: Any) -> None:
    # Add cache tokens if present (don't add if 0)
    if hasattr(metadata, "cached_content_token_count"):
        cache_tokens = metadata.cached_content_token_count
        if cache_tokens and cache_tokens > 0:
            usage["cache_read_input_tokens"] = cache_tokens
            # Gemini counts cached_content_token_count inside prompt_token_count, so
            # declare the accounting model rather than leaving ingestion to infer it.
            # Under explicit context caching the two counts come from separate
            # measurements and can disagree by a few percent, which makes inference
            # from the token counts alone unreliable.
            usage["cache_reporting_exclusive"] = False

    # Add reasoning tokens if present (don't add if 0)
    if hasattr(metadata, "thoughts_token_count"):
        reasoning_tokens = metadata.thoughts_token_count
        if reasoning_tokens and reasoning_tokens > 0:
            usage["reasoning_tokens"] = reasoning_tokens


def _format_streaming_part(part: Any) -> Optional[FormattedContentItem]:
    if hasattr(part, "function_call") and part.function_call:
        function_call = part.function_call
        return _function_call_block(
            function_call.name,
            function_call.args,
            getattr(function_call, "id", None),
        )

    return _format_part(part)


def _merge_streaming_blocks(
    accumulated_content: List[Any],
) -> List[FormattedContentItem]:
    content: List[FormattedContentItem] = []
    text_parts = []

    for item in accumulated_content:
        if isinstance(item, str):
            # Legacy support: accumulate strings
            text_parts.append(item)
        elif isinstance(item, dict):
            # New format: content blocks
            if item.get("type") == "text":
                text_parts.append(item.get("text", ""))
            else:
                # If we have accumulated text, add it first
                if text_parts:
                    content.append(
                        {
                            "type": "text",
                            "text": "".join(text_parts),
                        }
                    )
                    text_parts = []

                if item.get("type") == "function":
                    content.append(_format_streaming_function(item))
                else:
                    content.append(item)

    # Add any remaining text
    if text_parts:
        content.append(
            {
                "type": "text",
                "text": "".join(text_parts),
            }
        )

    return content


def _format_streaming_function(item: Dict[str, Any]) -> FormattedContentItem:
    # Add the function call
    function_block: Dict[str, Any] = {
        "type": "function",
        "function": item.get("function", {}),
    }
    if isinstance(item.get("id"), str):
        function_block["id"] = item["id"]
    return function_block


def _format_candidate_parts(
    candidate: Any, streaming: bool
) -> List[FormattedContentItem]:
    content: List[FormattedContentItem] = []
    if not (hasattr(candidate, "content") and candidate.content):
        return content
    if hasattr(candidate.content, "parts") and candidate.content.parts:
        for part in candidate.content.parts:
            block = (
                _format_streaming_part(part)
                if streaming
                else _format_response_part(part)
            )
            if block is not None:
                content.append(block)
    return content


def _is_search_function_part(part: Any) -> bool:
    if hasattr(part, "function_call") and part.function_call:
        function_name = getattr(part.function_call, "name", "").lower()

        if "google_search" in function_name or "grounding" in function_name:
            return True
    return False
