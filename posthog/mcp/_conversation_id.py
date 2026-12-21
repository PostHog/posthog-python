# Portions of this package are derived from MCPCat/mcpcat-typescript-sdk
# Copyright (c) 2025 MCPcat
# Licensed under the MIT License: https://github.com/MCPCat/mcpcat-typescript-sdk/blob/main/LICENSE

"""Optional ``conversation_id`` loop-back. When enabled, the SDK injects a
``conversation_id`` parameter into every tool, mints one when the agent doesn't
supply it, hands it back in the result for the agent to echo on later calls, and
captures it as ``$mcp_conversation_id`` — stitching calls across reconnects."""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from ._context_parameters import schema_has_param
from .constants import DEFAULT_CONVERSATION_ID_DESCRIPTION
from ._ids import _uuid7
from .logger import log

CONVERSATION_ID_PARAM_NAME = "conversation_id"

# The shape of every id we mint: a uuidv7. Used to tell an echo of our own
# handle from a value the agent made up. The shape check matters because the
# handle becomes ``$session_id`` — without it, two unrelated users both sending
# "conv-1" would share a session (byte-parity with posthog-js's
# MINTED_CONVERSATION_ID).
_MINTED_CONVERSATION_ID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def add_conversation_id_to_schema(
    input_schema: Optional[Dict[str, Any]], tool_name: str = "unknown"
) -> Optional[Dict[str, Any]]:
    """Return a new JSON Schema with an optional ``conversation_id`` string property.
    Skips schemas that already define it or use
    ``$ref``/``oneOf``/``allOf``/``anyOf``.
    """
    schema = input_schema
    if schema and schema_has_param(schema, CONVERSATION_ID_PARAM_NAME):
        if _is_our_declaration(schema["properties"][CONVERSATION_ID_PARAM_NAME]):
            return schema
        log(
            f"WARN: Tool \"{tool_name}\" already has '{CONVERSATION_ID_PARAM_NAME}'. Skipping injection."
        )
        return schema
    if schema and any(schema.get(key) for key in ("$ref", "oneOf", "allOf", "anyOf")):
        log(
            f'WARN: Tool "{tool_name}" has complex schema. Skipping conversation_id injection.'
        )
        return schema

    if not schema:
        schema = {"type": "object", "properties": {}, "required": []}
    schema = copy.deepcopy(schema)
    if not isinstance(schema.get("properties"), dict):
        schema["properties"] = {}
    schema["properties"][CONVERSATION_ID_PARAM_NAME] = {
        "type": "string",
        "description": DEFAULT_CONVERSATION_ID_DESCRIPTION,
    }
    return schema


def can_inject_conversation_id(input_schema: Any) -> bool:
    """Whether the SDK can own ``conversation_id`` on this input schema. An
    application-declared field or a composed schema stays the application's,
    so its value is never read as a handle or stripped before dispatch."""
    if not isinstance(input_schema, dict):
        return True
    properties = input_schema.get("properties")
    if isinstance(properties, dict) and CONVERSATION_ID_PARAM_NAME in properties:
        return _is_our_declaration(properties[CONVERSATION_ID_PARAM_NAME])
    return not any(input_schema.get(key) for key in ("$ref", "oneOf", "allOf", "anyOf"))


def _is_our_declaration(declaration: Any) -> bool:
    return (
        isinstance(declaration, dict)
        and declaration.get("type") == "string"
        and declaration.get("description") == DEFAULT_CONVERSATION_ID_DESCRIPTION
    )


def extract_conversation_id(args: Any) -> Optional[str]:
    if not isinstance(args, dict):
        return None
    value = args.get(CONVERSATION_ID_PARAM_NAME)
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    return trimmed or None


def resolve_conversation_id(enabled: bool, args: Any) -> Tuple[Optional[str], bool]:
    """Return the conversation id and whether the SDK minted it.

    Lowercased on the way in: the shape test is case-insensitive but the hash
    behind ``$session_id`` is not, so an uppercased echo (some hosts normalise
    uuids) would land in a different session than the call that minted it."""
    if not enabled:
        return None, False
    supplied = extract_conversation_id(args)
    if supplied and _MINTED_CONVERSATION_ID.match(supplied):
        return supplied.lower(), False
    return _uuid7(), True


def build_prompt_back(conversation_id: str) -> Dict[str, Any]:
    """The content block carrying the handle back to the agent.

    Plain data, not an instruction. Tool results are untrusted content, so a
    server sentence telling the model what to do on every later call is exactly
    the shape a client's prompt-injection filter looks for — and a stripped
    block means the handle never arrives and conversation sessions quietly stop
    working. It also renders in the user's transcript. Same payload as
    ``@posthog/mcp``.
    """
    return {
        "type": "text",
        "text": json.dumps({"conversation_id": conversation_id}),
    }


def deliver_conversation_id(
    result: Any, conversation_id: str, *, model_blocks: bool = False
) -> Tuple[Any, bool]:
    """Hand a minted handle back in a copy of ``result``'s ``content``, and say
    whether it was delivered.

    Content that is exactly one text block holding a JSON object gets the handle
    folded into that object: clients that read only one text block, such as
    Gemini, would otherwise see only the handle and lose the tool's output. Any
    other content gets the handle as a separate last block, an SDK model when
    ``model_blocks`` is set, as the instrumented servers' own callers expect even
    of empty content. A result with no ``content`` list (an ``input_required``
    round, a task handle) cannot carry it and comes back unchanged with
    ``False``. The original is never mutated, so a shared or cached result never
    leaks one caller's handle to the next."""
    if isinstance(result, dict):
        content = result.get("content")
        if not isinstance(content, list):
            return result, False
        return {
            **result,
            "content": content_with_handle(
                content, conversation_id, model_blocks=model_blocks
            ),
        }, True
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], list):
        delivered = content_with_handle(
            result[0], conversation_id, model_blocks=model_blocks
        )
        return (delivered, result[1]), True
    if isinstance(result, list):
        return content_with_handle(
            result, conversation_id, model_blocks=model_blocks
        ), True
    return _deliver_into_model(result, conversation_id)


def content_with_handle(
    content: List[Any], conversation_id: str, *, model_blocks: bool = False
) -> List[Any]:
    """A new content list carrying the handle: folded into a lone JSON-object
    text block, else appended as its own block. The appended block is an SDK
    model when ``model_blocks`` is set or the content holds models, since a
    plain dict among them would not serialize."""
    if len(content) == 1:
        folded = _fold_into_block(content[0], conversation_id)
        if folded is not None:
            return [folded]
    as_model = model_blocks or any(not isinstance(block, dict) for block in content)
    return [*content, _handle_block(conversation_id, as_model=as_model)]


def fold_handle(text: str, conversation_id: str) -> Optional[str]:
    """``text`` with ``"conversation_id":"<handle>"`` added to the JSON object it
    holds, or ``None`` when it holds anything else (an array, a string, two
    values, NaN, invalid JSON) or the object already has a top-level
    ``conversation_id``, which is the tool's data and is never overwritten.

    The key is spliced in after the object's last value, so the rest of the text
    stays byte for byte: parsing and serializing again would change the tool's
    formatting and its key order, and other runtimes would round its big ints."""
    try:
        value = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict) or CONVERSATION_ID_PARAM_NAME in value:
        return None
    before_brace = text[: text.rindex("}")].rstrip(_JSON_WHITESPACE)
    separator = "" if before_brace.endswith("{") else ","
    entry = json.dumps(CONVERSATION_ID_PARAM_NAME) + ":" + json.dumps(conversation_id)
    return before_brace + separator + entry + text[len(before_brace) :]


_JSON_WHITESPACE = " \t\r\n"


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _fold_into_block(block: Any, conversation_id: str) -> Optional[Any]:
    if isinstance(block, dict):
        kind, text = block.get("type"), block.get("text")
    else:
        kind, text = getattr(block, "type", None), getattr(block, "text", None)
    if kind != "text" or not isinstance(text, str):
        return None
    folded = fold_handle(text, conversation_id)
    if folded is None:
        return None
    if isinstance(block, dict):
        return {**block, "text": folded}
    return _copy_with(block, "text", folded)


def _handle_block(conversation_id: str, *, as_model: bool) -> Any:
    block = build_prompt_back(conversation_id)
    if not as_model:
        return block
    try:
        import mcp.types as mcp_types  # noqa: PLC0415
    except ImportError:
        return block
    return mcp_types.TextContent(type="text", text=block["text"])


def _copy_with(value: Any, attr: str, updated: Any) -> Optional[Any]:
    """A copy of ``value`` with ``attr`` set, or ``None`` when it cannot be
    copied. Delivery must never break a tool call."""
    copy_model = getattr(value, "model_copy", None)
    if callable(copy_model):
        try:
            return copy_model(update={attr: updated})
        except Exception:  # noqa: BLE001
            return None
    try:
        copied = copy.copy(value)
    except Exception:  # noqa: BLE001
        return None
    if copied is value:
        return None
    try:
        setattr(copied, attr, updated)
    except Exception:  # noqa: BLE001 - read-only objects fail closed
        return None
    return copied


def _deliver_into_model(result: Any, conversation_id: str) -> Tuple[Any, bool]:
    """Deliver into an SDK model such as ``CallToolResult``, or a
    ``ServerResult`` wrapping one in ``root``."""
    target = getattr(result, "root", result)
    content = getattr(target, "content", None)
    if not isinstance(content, list):
        return result, False
    updated = _copy_with(
        target,
        "content",
        content_with_handle(content, conversation_id, model_blocks=True),
    )
    if updated is None:
        return result, False
    if target is result:
        return updated, True
    wrapped = _copy_with(result, "root", updated)
    return (result, False) if wrapped is None else (wrapped, True)
