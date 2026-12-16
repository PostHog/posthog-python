"""Media redaction for OpenTelemetry spans exported to PostHog."""

import json
from typing import TYPE_CHECKING, Any, List, Optional, Sequence

from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.util.types import Attributes, AttributeValue

from ..sanitization import redact_media
from ._span_copy import _replace_attributes

if TYPE_CHECKING:
    from ...client import Client


def _otel_media_redaction_enabled(client: Optional["Client"]) -> bool:
    """Media is removed only when full AI capture is explicitly off."""
    if client is not None:
        if getattr(client, "enable_full_ai_capture", False) is True:
            return False
        # Set at construction: an explicit True here means the flag was switched off since.
        return getattr(client, "_enable_full_ai_capture_explicit", None) is not None
    # Imported here so later changes to the module-level setting still apply.
    from ... import enable_full_ai_capture

    return enable_full_ai_capture is False


def _redact_string(value: str) -> str:
    if value.lstrip().startswith(("{", "[")):
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        if isinstance(parsed, (dict, list)):
            redacted = redact_media(parsed)
            return value if redacted == parsed else json.dumps(redacted)
    return redact_media(value)


def _redact_value(value: AttributeValue) -> AttributeValue:
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
        redacted = [_redact_string(v) for v in value]
        return value if redacted == list(value) else tuple(redacted)
    return value


def _without_media(attributes: Attributes) -> Optional[dict]:
    """The attributes with media replaced, or None when nothing changed."""
    if not attributes:
        return None
    redacted: dict[str, Any] = {key: _redact_value(v) for key, v in attributes.items()}
    if all(redacted[key] is attributes[key] for key in attributes):
        return None
    return redacted


def _without_media_events(events: Sequence[Event]) -> Optional[List[Event]]:
    changed = False
    out = []
    for event in events:
        attributes = _without_media(event.attributes)
        if attributes is None:
            out.append(event)
            continue
        changed = True
        out.append(
            Event(name=event.name, attributes=attributes, timestamp=event.timestamp)
        )
    return out if changed else None


def _without_media_span(span: ReadableSpan) -> ReadableSpan:
    """Return ``span`` with base64 media in its attributes and events replaced by placeholders."""
    attributes = _without_media(span.attributes)
    events = _without_media_events(span.events)
    if attributes is None and events is None:
        return span
    return _replace_attributes(
        span,
        attributes if attributes is not None else dict(span.attributes or {}),
        events if events is not None else span.events,
    )
