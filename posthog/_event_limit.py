import logging
import threading
from dataclasses import dataclass
from typing import Optional, Protocol

AI_STARTING_MAX_EVENT_BYTES = 12_000_000
AI_MAX_EVENT_BYTES_CEILING = 48_000_000
# A tiny reported cap would refuse every AI request with nothing able to
# correct it, so learned caps below this are ignored.
AI_MIN_LEARNED_EVENT_BYTES = 1_000_000
_MAX_CAP_DIGITS = len(str(AI_MAX_EVENT_BYTES_CEILING))

MAX_EVENT_BYTES_HEADER = "PostHog-Max-Event-Bytes"


class EventLimit(Protocol):
    """A lane's per-event size limit, read each time an event is sized."""

    def limit(self) -> int: ...

    def reinit_after_fork(self) -> None: ...


@dataclass(frozen=True)
class FixedEventLimit:
    max_bytes: int

    def limit(self) -> int:
        return self.max_bytes

    def reinit_after_fork(self) -> None:
        pass


def parse_max_event_bytes(value: object) -> Optional[int]:
    """Read a cap capture reported, or None when it is not a decimal integer
    from ``AI_MIN_LEARNED_EVENT_BYTES`` to ``AI_MAX_EVENT_BYTES_CEILING``."""
    # The length check runs first: int() raises on strings past Python's digit limit.
    if (
        isinstance(value, str)
        and len(value) <= _MAX_CAP_DIGITS
        and value.isascii()
        and value.isdigit()
    ):
        value = int(value)
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and AI_MIN_LEARNED_EVENT_BYTES <= value <= AI_MAX_EVENT_BYTES_CEILING
    ):
        return value
    return None


class AiEventCap:
    """The AI lane's per-event limit: ``capture_ai_max_event_bytes``, lowered
    to the cap capture last reported for this project."""

    def __init__(self, option: Optional[int], log: logging.Logger) -> None:
        self._option = option
        self._log = log
        self._learned: Optional[int] = None
        self._warned = False
        self._warn_lock = threading.Lock()

    def observe_cap(self, value: object) -> None:
        cap = parse_max_event_bytes(value)
        if cap is None:
            return
        self._learned = cap
        if self._option is None or cap >= self._option:
            return
        with self._warn_lock:
            if self._warned:
                return
            self._warned = True
        self._log.warning(
            "capture_ai_max_event_bytes is %d bytes but this project's cap is %d; "
            "larger AI events lose their content",
            self._option,
            cap,
        )

    def reinit_after_fork(self) -> None:
        # A parent thread may hold the lock at fork time; never acquire it in the child.
        self._warn_lock = threading.Lock()

    def limit(self) -> int:
        caps = [cap for cap in (self._option, self._learned) if cap is not None]
        return min(caps, default=AI_STARTING_MAX_EVENT_BYTES)
