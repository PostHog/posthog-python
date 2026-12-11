import logging
import math
import os
from typing import TYPE_CHECKING, Any, Optional

from .capture_event import _resolve_default_property
from .feature_flags import _hash
from .utils import clean

if TYPE_CHECKING:
    from .capture_event import _EventDefaults

__all__ = ["AI_TRACE_SAMPLE_RATE_ENV_VAR"]

AI_TRACE_SAMPLE_RATE_ENV_VAR = "POSTHOG_AI_TRACE_SAMPLE_RATE"


def _normalize_utf8_text(text: str) -> str:
    # Replace lone surrogates with U+FFFD so UTF-8 encoding never raises
    # UnicodeEncodeError and matches JS TextEncoder behavior.
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _should_sample_ai_trace(trace_id: str, rate: float) -> bool:
    """Return True if the trace should be kept under the sample rate."""
    if rate <= 0.0:
        return False
    if rate >= 1.0:
        return True
    return _hash("ai_trace", _normalize_utf8_text(trace_id)) < rate


def _resolve_ai_trace_sample_rate(
    kwarg: Optional[float], log: logging.Logger
) -> Optional[float]:
    raw_val: Any
    if kwarg is not None:
        raw_val = kwarg
        source = "ai_trace_sample_rate"
    else:
        env_val = os.environ.get(AI_TRACE_SAMPLE_RATE_ENV_VAR)
        if env_val is None or not env_val.strip():
            return None
        raw_val = env_val.strip()
        source = AI_TRACE_SAMPLE_RATE_ENV_VAR

    if isinstance(raw_val, bool):
        log.warning(
            "Invalid %s: %r. Expected a float between 0.0 and 1.0. Ignoring.",
            source,
            raw_val,
        )
        return None

    try:
        val = float(raw_val)
    except (ValueError, TypeError, OverflowError):
        log.warning(
            "Invalid %s: %r. Expected a float between 0.0 and 1.0. Ignoring.",
            source,
            raw_val,
        )
        return None

    if not math.isfinite(val) or not (0.0 <= val <= 1.0):
        log.warning(
            "%s out of range [0.0, 1.0]: %r. Ignoring.",
            source,
            val,
        )
        return None

    return val


def _sample_ai_trace_event(
    msg: dict[str, Any],
    rate: Optional[float],
    log: logging.Logger,
    defaults: Optional["_EventDefaults"] = None,
) -> bool:
    """Evaluate whether an event should be kept under ai_trace_sample_rate.

    Returns False if the event is an $ai_* event with a valid string $ai_trace_id
    that is dropped by the hash-based sample rate. Returns True if the event
    should be kept. When kept, injects $ai_trace_sample_rate into msg["properties"].
    """
    if rate is None or rate >= 1.0:
        return True

    event_name = msg.get("event")
    if not (isinstance(event_name, str) and event_name.startswith("$ai_")):
        return True

    props = msg.get("properties")
    if not isinstance(props, dict):
        return True

    # Sync capture samples before clean(msg), so coerce values such as uuid.UUID here.
    trace_id = clean(_resolve_default_property(props, defaults, "$ai_trace_id"))
    if not isinstance(trace_id, str) or not trace_id.strip():
        return True

    if not _should_sample_ai_trace(trace_id, rate):
        log.debug(
            "Event %s dropped by ai_trace_sample_rate (trace_id=%s)",
            event_name,
            trace_id,
        )
        return False

    props["$ai_trace_sample_rate"] = rate
    return True
