"""Size of a tool result, for ``$mcp_response_bytes``."""

import json
from typing import Any, Dict, Optional, Tuple

from ._output_instructions import _STRUCTURED_CONTENT_ATTRS


def tool_result_bytes(result: Any) -> Optional[int]:
    """The UTF-8 bytes of a tool result's ``content`` and ``structuredContent`` as
    compact JSON. The rest of the result is left out because MCP SDKs add
    different defaults there, which would give the same tool different sizes.
    ``None`` when there is nothing to measure or it does not serialize, never 0."""
    try:
        content, structured = _tool_output(result)
        measured: Dict[str, Any] = {}
        if isinstance(content, (list, tuple)):
            measured["content"] = content
        if structured is not None:
            measured["structuredContent"] = structured
        return _json_bytes(measured) if measured else None
    except Exception:  # noqa: BLE001 - a size is never worth losing the event over
        return None


def _tool_output(result: Any) -> Tuple[Any, Any]:
    # FastMCP 1.x returns the content list, alone or with the structured content.
    if isinstance(result, list):
        return result, None
    if isinstance(result, tuple):
        return result if len(result) == 2 else (None, None)
    if not isinstance(result, dict):
        target = getattr(result, "root", result)
        names = ("content", *_STRUCTURED_CONTENT_ATTRS)
        result = {name: getattr(target, name, None) for name in names}
    structured = [result.get(name) for name in _STRUCTURED_CONTENT_ATTRS]
    return result.get("content"), next((s for s in structured if s is not None), None)


def _json_bytes(value: Any) -> int:
    try:
        # What the MCP SDK itself serializes results with. It comes with `mcp`,
        # which a `PostHogMCP` caller may not have installed.
        from pydantic_core import to_json  # noqa: PLC0415
    except ImportError:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return len(text.encode("utf-8"))
    return len(to_json(value, by_alias=True, exclude_none=True, inf_nan_mode="null"))
