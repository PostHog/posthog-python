"""Run the host's ``classify_error`` callback on a failed tool call."""

from __future__ import annotations

import inspect
from typing import Any, Dict

from ._input_required import INPUT_REQUIRED_ERROR_TYPE
from ._internal import MCPAnalyticsData
from ._posthog_events import is_error_type, raised_by_tool, sent_error_details
from ._sanitization import sanitize_event
from ._truncation import truncate_event
from .logger import warn
from .session import ResolvedSession, bind_in_tool_session
from .types import ToolErrorClassification, ToolErrorContext


def classify_tool_error(
    event: Dict[str, Any],
    data: MCPAnalyticsData,
    session: ResolvedSession,
    error: Any,
) -> None:
    """Apply the host's classification to a failed ``$mcp_tool_call`` event. Call
    it once per call, after the failure is set on ``event``. A classifier that
    fails leaves ``event`` as it was."""
    classify = data.options.classify_error
    # The framework ended an `input_required` call before the tool had an
    # outcome of its own.
    if classify is None or event.get("error_type") == INPUT_REQUIRED_ERROR_TYPE:
        return
    try:
        # Only what the details are read from, so a large payload is not
        # sanitized twice.
        failure = {
            key: event.get(key)
            for key in (
                "event_type",
                "resource_name",
                "error_type",
                "withhold_error_text",
            )
        }
        failure["error"] = _without_stack_frames(event["error"])
        error_type, error_message = sent_error_details(
            truncate_event(sanitize_event(failure))
        )
        failed_call = ToolErrorContext(
            tool_name=event.get("resource_name") or "",
            error_type=error_type or "Error",
            error_message=error_message or "",
            error=raised_by_tool(error, event["error"]),
        )
        # An event the classifier captures belongs to this call's session.
        with bind_in_tool_session(data, session):
            # Host code, so the declared return type is not a guarantee.
            classification: Any = classify(failed_call)
        if classification is None:
            return
        if not isinstance(classification, ToolErrorClassification):
            if inspect.iscoroutine(classification):
                # Never awaited on purpose; closing it avoids Python's warning.
                classification.close()
            warn(
                "Warning: classify_error must return a ToolErrorClassification or "
                "None and cannot be async, so its value is ignored"
            )
            return
        if is_error_type(classification.error_type):
            event["error_type"] = classification.error_type
        if isinstance(classification.expected, bool):
            event["error_expected"] = classification.expected
    except Exception as err:  # noqa: BLE001 - analytics callbacks are isolated
        # Not its message, which can repeat the tool's failure text.
        warn(f"Warning: classify_error raised {type(err).__name__}")


def _without_stack_frames(error: Dict[str, Any]) -> Dict[str, Any]:
    """The details never read the frames, which are most of the sanitizing work."""
    return {
        **error,
        "$exception_list": [
            {key: value for key, value in entry.items() if key != "stacktrace"}
            for entry in error.get("$exception_list") or []
        ],
    }
