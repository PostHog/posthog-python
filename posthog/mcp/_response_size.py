"""Size of a tool result, for ``$mcp_response_bytes``."""

import json
import math
from typing import Any, Dict, Optional, Tuple

from ._output_instructions import _STRUCTURED_CONTENT_ATTRS, _read_attr

# Step the size is rounded up to when responses are not captured.
_ROUNDED_BYTES = 1024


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


def rounded_tool_result_bytes(result: Any) -> Optional[int]:
    """``tool_result_bytes`` rounded up to the next KiB, for a server that does not
    capture responses. The exact size can give a short answer away: ``true`` and
    ``false`` differ by one byte."""
    size = tool_result_bytes(result)
    return None if size is None else math.ceil(size / _ROUNDED_BYTES) * _ROUNDED_BYTES


def converted_tool_result(result: Any) -> Any:
    """The tool result FastMCP 1.x's ``convert_result`` stands for: it returns the
    content list, alone or with the structured content, or a finished result."""
    if isinstance(result, list):
        return {"content": result}
    if isinstance(result, tuple) and len(result) == 2:
        return {"content": result[0], "structuredContent": result[1]}
    return result


def _tool_output(result: Any) -> Tuple[Any, Any]:
    if isinstance(result, dict):
        structured = [result.get(name) for name in _STRUCTURED_CONTENT_ATTRS]
        return result.get("content"), next(
            (value for value in structured if value is not None), None
        )
    target = getattr(result, "root", result)
    content = getattr(target, "content", None)
    return content, _read_attr(target, _STRUCTURED_CONTENT_ATTRS)[1]


def _json_bytes(value: Any) -> int:
    try:
        # What the MCP SDK itself serializes results with. It comes with `mcp`,
        # which a `PostHogMCP` caller may not have installed.
        from pydantic_core import to_json  # noqa: PLC0415
    except ImportError:
        return len(_dumps(value).encode("utf-8"))
    return len(to_json(value, by_alias=True, exclude_none=True, inf_nan_mode="null"))


def _dumps(value: Any) -> str:
    def dumps(data: Any) -> str:
        return json.dumps(
            data, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )

    try:
        return dumps(value)
    except ValueError:
        return dumps(_without_nan(value))


def _without_nan(value: Any) -> Any:
    """``value`` with null for NaN and the infinities, which JSON does not have."""
    if isinstance(value, dict):
        return {key: _without_nan(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_without_nan(item) for item in value]
    return None if isinstance(value, float) and not math.isfinite(value) else value
