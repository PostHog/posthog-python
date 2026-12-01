import logging
from collections.abc import Awaitable, Callable
from typing import Any, Optional

HEAVY_AI_PROPERTIES: tuple[str, ...] = (
    "$ai_input",
    "$ai_output",
    "$ai_output_choices",
    "$ai_input_state",
    "$ai_output_state",
    "$ai_tools",
)

CONTENT_REMOVAL_REASON_PROPERTY = "$ai_content_removal_reason"
BYTES_BEFORE_REMOVAL_PROPERTY = "$ai_event_bytes_before_removal"
EVENT_TOO_LARGE = "event_too_large"


def remove_ai_content(
    event: dict[str, Any], bytes_before_removal: int
) -> Optional[dict[str, Any]]:
    properties = event.get("properties")
    if not isinstance(properties, dict):
        return None
    if not any(name in properties for name in HEAVY_AI_PROPERTIES):
        return None
    kept = {k: v for k, v in properties.items() if k not in HEAVY_AI_PROPERTIES}
    kept[CONTENT_REMOVAL_REASON_PROPERTY] = EVENT_TOO_LARGE
    kept[BYTES_BEFORE_REMOVAL_PROPERTY] = bytes_before_removal
    return {**event, "properties": kept}


def log_content_removed(
    log: logging.Logger,
    event: dict[str, Any],
    bytes_before_removal: int,
    bytes_after_removal: int,
    limit: int,
) -> None:
    # Name and sizes only: AI events may carry unredacted multimodal payloads.
    log.warning(
        "Event %s (%d bytes) exceeds the %dKiB limit, sending it without its content (%d bytes).",
        event.get("event"),
        bytes_before_removal,
        limit // 1024,
        bytes_after_removal,
    )


def fit_ai_event(
    event: dict[str, Any],
    event_size: int,
    max_size: int,
    measure: Callable[[dict[str, Any]], int],
    log: logging.Logger,
) -> Optional[tuple[dict[str, Any], int]]:
    """Returns the event without its content and its new size, or None when that still does not fit."""
    stripped = remove_ai_content(event, event_size)
    if stripped is None:
        return None
    stripped_size = measure(stripped)
    if stripped_size > max_size:
        return None
    log_content_removed(log, event, event_size, stripped_size, max_size)
    return stripped, stripped_size


async def fit_ai_event_async(
    event: dict[str, Any],
    event_size: int,
    max_size: int,
    measure: Callable[[dict[str, Any]], Awaitable[int]],
    log: logging.Logger,
) -> Optional[tuple[dict[str, Any], int]]:
    stripped = remove_ai_content(event, event_size)
    if stripped is None:
        return None
    stripped_size = await measure(stripped)
    if stripped_size > max_size:
        return None
    log_content_removed(log, event, event_size, stripped_size, max_size)
    return stripped, stripped_size
