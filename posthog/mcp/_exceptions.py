# Portions of this package are derived from MCPCat/mcpcat-typescript-sdk
# Copyright (c) 2025 MCPcat
# Licensed under the MIT License: https://github.com/MCPCat/mcpcat-typescript-sdk/blob/main/LICENSE

"""Build PostHog error-tracking properties (``$exception_list`` /
``$exception_level``) from arbitrary thrown values, reusing posthog-python's own
``exceptions_from_error_tuple`` so MCP tool failures group and symbolicate the
same way as exceptions from any other PostHog SDK.
"""

from __future__ import annotations

from typing import Any, Dict, Iterator, List, Optional, Set

from posthog.exception_utils import exceptions_from_error_tuple

from .types import ErrorProperties


def capture_exception(error: Any, *, withhold_text: bool = False) -> ErrorProperties:
    """Return the ``$exception_list`` shape for any thrown value (Exception,
    string, CallToolResult, or arbitrary object).

    ``withhold_text`` keeps the failure's own words out of the result, for a
    value whose message is all it carries."""
    if isinstance(error, BaseException):
        exc_info = (type(error), error, error.__traceback__)
        return {
            "$exception_list": exceptions_from_error_tuple(exc_info),
            "$exception_level": "error",
        }

    if withhold_text:
        # Reading the result's content is what withholding the text forbids, so
        # the error flag alone decides the shape and the message stays empty.
        return _from_message("", synthetic=_has_error_flag(error))

    # MCP SDK converts tool errors to a CallToolResult, which carries only a
    # human-readable message — extract it so the exception still says something.
    if _is_call_tool_result(error):
        # Nothing was thrown: the framework turned the failure into a response,
        # so the exception the SDK reports for it is synthetic.
        return _from_message(_extract_call_tool_result_message(error), synthetic=True)

    if isinstance(error, str):
        return _from_message(error)

    return _from_message(_safe_str(error))


_STATUS_ATTRIBUTES = ("status_code", "statusCode", "status")
_MAX_CHAIN_LINKS = 50


def http_status(error: Any) -> Optional[int]:
    """The HTTP status behind a failure, for ``$mcp_error_status``: the first
    one found walking the raised exception's cause chain inward, so a status the
    tool raised itself beats the one on the error it wrapped (httpx and requests
    keep theirs on ``response.status_code``)."""
    for link in _cause_chain(error):
        for holder in (link, _attribute(link, "response")):
            for name in _STATUS_ATTRIBUTES:
                status = _attribute(holder, name)
                if (
                    isinstance(status, int)
                    and not isinstance(status, bool)
                    and 100 <= status <= 599
                ):
                    return int(status)
    return None


def _cause_chain(error: Any) -> Iterator[BaseException]:
    """The chain a traceback prints, capped like ``$exception_list``."""
    seen: Set[int] = set()
    link = error
    while (
        isinstance(link, BaseException)
        and id(link) not in seen
        and len(seen) < _MAX_CHAIN_LINKS
    ):
        seen.add(id(link))
        yield link
        if link.__cause__ is not None:
            link = link.__cause__
        else:
            link = None if link.__suppress_context__ else link.__context__


def _attribute(value: Any, name: str) -> Any:
    # A third-party property can raise anything; a failed probe must not drop the event.
    try:
        return getattr(value, name, None)
    except Exception:
        return None


def _from_message(message: str, synthetic: bool = False) -> ErrorProperties:
    return {
        "$exception_list": [
            {
                # `synthetic` is stated either way, as the core exception path
                # does, because the SDK knows whether anything was thrown.
                "mechanism": {
                    "type": "generic",
                    "handled": True,
                    "synthetic": synthetic,
                },
                "type": "Error",
                "value": message,
            }
        ],
        "$exception_level": "error",
    }


def _has_error_flag(value: Any) -> bool:
    """The CallToolResult check minus the content read, for a result whose text
    must not be touched."""
    if isinstance(value, dict):
        return "isError" in value
    return hasattr(value, "is_error") or hasattr(value, "isError")


def _is_call_tool_result(value: Any) -> bool:
    """Detect a CallToolResult error (``{isError, content: [...]}``), whether a
    dict or a pydantic model from the ``mcp`` SDK."""
    if isinstance(value, dict):
        return "isError" in value and isinstance(value.get("content"), list)
    return (hasattr(value, "is_error") or hasattr(value, "isError")) and isinstance(
        getattr(value, "content", None), list
    )


def _extract_call_tool_result_message(result: Any) -> str:
    content = (
        result.get("content")
        if isinstance(result, dict)
        else getattr(result, "content", [])
    )
    texts: List[str] = []
    for part in content or []:
        part_type = (
            part.get("type") if isinstance(part, dict) else getattr(part, "type", None)
        )
        text = (
            part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
        )
        if part_type == "text" and isinstance(text, str):
            texts.append(text)
    return " ".join(texts).strip() or "Unknown error"


def _safe_str(value: Any) -> str:
    try:
        return str(value)
    except Exception:
        return "Unknown error"
