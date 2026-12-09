import asyncio
import json
import logging
from typing import Any, Optional

from .request import DatetimeSerializer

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


def log_content_removed_for_resend(
    log: logging.Logger,
    event: dict[str, Any],
    bytes_before_removal: int,
    bytes_after_removal: int,
    limit: Optional[int],
) -> None:
    log.warning(
        "Capture refused event %s (%d bytes) as too large (limit: %s), resending it without its content (%d bytes).",
        event.get("event"),
        bytes_before_removal,
        f"{limit} bytes" if limit is not None else "not reported",
        bytes_after_removal,
    )


def serialized_properties_size(event: dict[str, Any]) -> int:
    """PostHog applies its per-event AI cap to the serialized properties alone."""
    return len(
        json.dumps(
            event.get("properties"), cls=DatetimeSerializer, allow_nan=False
        ).encode()
    )


async def serialized_properties_size_async(event: dict[str, Any]) -> int:
    return await asyncio.to_thread(serialized_properties_size, event)


def fit_ai_event(
    event: dict[str, Any],
    properties_size: int,
    max_size: int,
    log: logging.Logger,
) -> Optional[tuple[dict[str, Any], int]]:
    """Returns the event without its content and its new properties size, or None when that still does not fit."""
    stripped = remove_ai_content(event, properties_size)
    if stripped is None:
        return None
    stripped_size = serialized_properties_size(stripped)
    if stripped_size > max_size:
        return None
    log_content_removed(log, event, properties_size, stripped_size, max_size)
    return stripped, stripped_size


async def fit_ai_event_async(
    event: dict[str, Any],
    properties_size: int,
    max_size: int,
    log: logging.Logger,
) -> Optional[tuple[dict[str, Any], int]]:
    stripped = remove_ai_content(event, properties_size)
    if stripped is None:
        return None
    stripped_size = await serialized_properties_size_async(stripped)
    if stripped_size > max_size:
        return None
    log_content_removed(log, event, properties_size, stripped_size, max_size)
    return stripped, stripped_size
